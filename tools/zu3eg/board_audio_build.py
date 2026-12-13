"""Prepare the board's resident speech image and compile its standalone Arm runtime."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import numpy as np

from opentpu import target as T
from opentpu.llm.qwen3 import amask_table, rope_tables
from .audio_matmul import MatrixBackend, TARGET, align, tensor
from .audio_native import NativeLanguage, NativeDepth, language_step
from .board_audio_kernels import decoder_body, vector, float_matmul, rotate_heads
from .build_audio import DEFAULT_SOURCE, DEFAULT_VOICE_OUT, file_sha256
from .build_ethernet import DEFAULT_WORKSPACE, TOOLS
from .jtag import program_words, ROOT, DDR_BASE

DEFAULT_BOARD_OUT = ROOT / 'build/zu3eg/lfm_board'
PARAM_RE = re.compile(r'param_sizes\[\d+\] = (\d+)u; // (\w+)')
FIELD_RE = re.compile(r'\s+(\w+)\* (\w+); // \(([^)]*)\)')
NODE_RE = re.compile(r'/\*\s*\* Operand:\s*(\S+).*?\*/\s*FUNC_PREFIX void (\w+)\((.*?)\)\s*\{', re.S)


def function_end(text, opening):
    depth, at = 1, opening + 1
    while depth:
        depth += (text[at] == '{') - (text[at] == '}')
        at += 1
    return at


class ImageBackend(MatrixBackend):
    def __init__(self, path):
        super().__init__(isa=True, memory_bytes=1, kernel='resident')
        # Physical 0x7d000000 and above belongs to incoming media requests.
        self.limit = 0x6d000000
        self.file = path.open('w+b')

    def write(self, address, value):
        raw = np.ascontiguousarray(value).view(np.uint8).reshape(-1)
        if address < 0 or address + raw.size > self.limit:
            raise MemoryError('Board image exceeds shared DDR')
        self.file.seek(address)
        self.file.write(raw)

    def append(self, value, step=128):
        at = align(self.next, step)
        self.write(at, value)
        self.next = at + np.asarray(value).nbytes
        return at

    def program(self, code):
        return self.append(program_words(self.cfg, code)), len(code)

    def close(self):
        self.file.truncate(self.next)
        self.file.close()


def compact_parameters(source, original, backend):
    shapes = {name: tuple(map(int, re.findall(r'\d+', dims))) for _, name, dims in FIELD_RE.findall(source)}
    offsets, old_at, selected = {}, 0, {}
    for size, name in PARAM_RE.findall(source):
        size = int(size)
        if any(part in name for part in ('speech', 'tensor_embedding__', 'tensor_audio_embedding__', 'tensor_detokenizer__')):
            value = np.memmap(original, np.uint8, 'r', offset=old_at, shape=(size,))
            at = backend.append(value, step=8)
            selected[name] = dict(address=at, size=size, shape=shapes[name])
            offsets[name] = at
            del value
        old_at += size
    start = source.index('static void* malloc_and_point_parameters')
    opening = source.index('{', start)
    end = function_end(source, opening)
    body = ['\n    (void)param_mem; (void)param_sizes;']
    for dtype, name, _ in FIELD_RE.findall(source[:source.index('} UnunionizedTensors;')]):
        address = DDR_BASE + offsets[name] if name in offsets else 0
        body.append(f'    params->{name} = ({dtype}*)(uintptr_t)0x{address:x}U;')
    body.append('    return NULL;\n')
    source = source[:opening + 1] + '\n'.join(body) + source[end - 1:]
    return source, selected


def compact_activation_sizes(source):
    def activation(match):
        return match[0] if any(s in match[3] for s in ('speech', 'tensor_embedding__', 'tensor_audio_embedding__')) else f'{match[1]}0{match[2]}{match[3]}'
    return re.sub(r'(activation_sizes_\d+\[\d+\] = )[^;]+(; // )(\w+)', activation, source)


def generated_wrapper(source, interface):
    # Discard the unused graph decoder and detokenizer branches. Their native PL programs
    # have their own compact parameters and state.
    for stage in (2, 3, 5):
        start = source.index(f'    if (tensor_stage[0] == {stage}) {{')
        end = function_end(source, source.index('{', start))
        source = source[:start] + source[end:]
    source = compact_activation_sizes(source)
    signature = re.search(r'void entry\((.*?)\) \{', source, re.S)[1]
    names = re.findall(r'\b(tensor_\w+)(?:\[|,|$)', signature)
    params = [x.strip() for x in signature.split(',')]
    # entry's first argument is the parameter image, followed by the typed tensors.
    declarations, args = [], ['NULL']
    for param in params[1:]:
        m = re.search(r'(?:const )?(\w+) (tensor_\w+)(.*)', param)
        dtype, name, dims = m.groups()
        # A dummy pointer serves removed graph stages. Native stages never read it.
        if name == 'tensor_stage':
            declarations.append(f'static {dtype} {name}{dims};')
        elif any(t in name for t in ('speech__', 'embedding__', 'audio_embedding__')):
            declarations.append(f'static {dtype} {name}{dims};')
        else:
            args.append('NULL')
            continue
        args.append(name)
    source += '\n' + '\n'.join(declarations) + '\n'
    source += 'static void graph_stage(int stage) { tensor_stage[0]=stage; entry(' + ','.join(args) + '); }\n'
    return source


def offload_speech_nodes(source, backend, vectors):
    replacements = []
    for match in NODE_RE.finditer(source):
        op, name, signature = match.groups()
        if not name.startswith('node_speech'):
            continue
        arguments = []
        for arg in signature.split(','):
            a = re.fullmatch(r'\s*(?:const )?(\w+)\s+(\w+)((?:\[\d+\])*)\s*', arg.replace('*', ' '))
            if a is None:
                arguments = []
                break
            dtype, aname, dims = a.groups()
            arguments.append((dtype, aname, tuple(map(int, re.findall(r'\d+', dims)))))
        if not arguments or any(a[0] != 'float' for a in arguments):
            continue
        opening, end = match.end() - 1, function_end(source, match.end() - 1)
        shapes = [a[2] for a in arguments]
        output_shape = shapes[-1]
        if op in ('Add', 'Sub', 'Mul', 'Div', 'Sqrt', 'Sigmoid', 'Relu', 'ReduceMean', 'Softmax', 'RMSNorm', 'Dot'):
            cols = shapes[0][-1] if shapes[0] else 1
            rows = math.prod(shapes[0]) // cols
            mode = 'none'
            if len(arguments) == 3:
                rhs = shapes[1]
                if math.prod(rhs) == 1:
                    mode = 'scalar'
                elif rhs == shapes[0]:
                    mode = 'full'
                elif math.prod(rhs) == cols:
                    mode = 'column'
                elif math.prod(rhs) == rows:
                    mode = 'row'
                else:
                    continue
            if op == 'ReduceMean' and (math.prod(output_shape) != rows or 'axes: (\t-1\t)' not in source[opening:end]):
                continue
            key = op, cols, mode
            if key not in vectors:
                nrows = min(rows, max(1, 4096 // cols))
                bshape = {'none': (1,), 'scalar': (1,), 'column': (cols,),
                          'row': (nrows,), 'full': (nrows, cols)}[mode]
                from opentpu.compiler import Tensor, Affine
                code = vector.trace(backend.cfg, 0, dict(
                    x=tensor(backend.input_address, nrows, cols),
                    b=Tensor(Affine(backend.input_address + (256 << 10)), bshape,
                             (cols, 1) if mode == 'full' else (1,)),
                    y=tensor(backend.output_address, nrows, 1 if op in ('ReduceMean', 'Dot') else cols),
                    kind=op, rows=nrows, cols=cols, broadcast=mode)).finish()
                # Single-row programs handle every tail without a separate numerical path.
                one = vector.trace(backend.cfg, 0, dict(
                    x=tensor(backend.input_address, 1, cols),
                    b=Tensor(Affine(backend.input_address + (256 << 10)),
                             (1, cols) if mode == 'full' else (cols,) if mode == 'column' else (1,),
                             (cols, 1) if mode == 'full' else (1,)),
                    y=tensor(backend.output_address, 1, 1 if op in ('ReduceMean', 'Dot') else cols),
                    kind=op, rows=1, cols=cols, broadcast=mode)).finish()
                vectors[key] = (len(vectors), nrows, backend.program(code), backend.program(one))
            index = vectors[key][0]
            rhs = arguments[1][1] if len(arguments) == 3 else 'NULL'
            body = f'\n board_vector({index},(const float*){arguments[0][1]},(const float*){rhs},(float*){arguments[-1][1]},{rows});\n'
        elif op == 'MatMul':
            # Generated attention tensors are ordinary contiguous batched matrices.
            m, k, n = shapes[0][-2], shapes[0][-1], shapes[1][-1]
            batches = math.prod(shapes[0][:-2])
            key = ('MatMul', m, k, n)
            if key not in vectors:
                code = float_matmul.trace(backend.cfg, 0, dict(
                    a=tensor(backend.input_address, m, k),
                    bt=tensor(backend.input_address + (256 << 10), n, k),
                    out=tensor(backend.output_address, m, n), m=m, n=n, k=k)).finish()
                vectors[key] = (len(vectors), 1, backend.program(code), backend.program(code))
            body = f'\n board_float_matmul({vectors[key][0]},(const float*)A,(const float*)B,(float*)Y,{batches},{m},{k},{n});\n'
        else:
            continue
        replacements.append((opening + 1, end - 1, body))
    for start, end, body in reversed(replacements):
        source = source[:start] + body + source[end:]
    return source


def build(args):
    out, profile = args.out.resolve(), args.profile.resolve()
    out.mkdir(parents=True, exist_ok=True)
    interface = json.loads((profile / 'interface.json').read_text())
    backend = ImageBackend(out / 'image.bin')
    owner = SimpleNamespace(backend=backend, stage_metrics={})
    checkpoint = args.source / 'build/lfm25_audio_1_5b_q4/weights'
    language = NativeLanguage(owner, checkpoint, profile, rows=4,
                              capacity=interface['profile']['cache_capacity'])
    depth = NativeDepth(owner, checkpoint, language.end)
    # RoPE and codebook tables are prepared data. Arm uses their resident addresses.
    arrays = {}
    for name, value in dict(depth_norms=np.stack(depth.norms), depth_embeddings=np.stack(depth.embeddings),
                            depth_bias=depth.bias).items():
        arrays[name] = backend.append(value.astype('<f4'))
    source = (profile / 'model.c').read_text()
    source, params = compact_parameters(source, profile / 'model.bin', backend)
    backend.file.flush()
    matrices = []
    for name, p in params.items():
        if name.endswith('_weight_Q4'):
            scale_name = name[:-len('_Q4')] + '_scales'
            if scale_name not in params:
                continue
            n, groups, blob = p['shape']
            k = groups * 32
            q = np.memmap(out/'image.bin', np.uint8, 'r', offset=p['address'], shape=(n, groups, blob))
            sc = np.memmap(out/'image.bin', '<f4', 'r', offset=params[scale_name]['address'], shape=(n, groups))
            matrix = backend.cache_packed(name, q, sc, None, 4, 32, k, n)
            matrices.append((p['address'], matrix))
            del q, sc
    vectors = {}
    source = offload_speech_nodes(source, backend, vectors)
    source = generated_wrapper(source, interface)
    (out/'graph.c').write_text(source)
    config = dict(version=1, target=TARGET, arch=asdict(backend.cfg), profile=interface['profile'],
                  input=backend.input_address, output=backend.output_address,
                  language_hidden=language.hidden_address, language_logits=language.logits_address,
                  language_io=language.image.io, depth_base=depth.base,
                  depth_hidden=depth.hidden_address, depth_logits=depth.logits_address,
                  depth_io=depth.image.io, arrays=arrays,
                  state=language.image.state_regions(), matrices=[], vectors=[])
    print('COMPILING_BOARD_PROGRAMS', flush=True)
    for at, matrix in matrices:
        programs = [backend.program(backend.compile(matrix, rows)[0]) for rows in range(1, 7)]
        config['matrices'].append(dict(source=at, k=matrix.k, n=matrix.n, programs=programs))
    config['depth_projection'] = [backend.program(backend.compile(depth.linear, 1)[0]),
                                   depth.linear.n, depth.linear.k]
    config['depth_programs'] = [backend.program(p) for p, _ in depth.programs]
    config['language_head'] = backend.program(language.head_program)
    config['decoder'] = []
    config['prefill'] = []
    for pos in range(language.image.cap):
        for rows in ((1, 4) if pos % 4 == 0 and pos + 4 <= language.image.cap else (1,)):
            if rows == 1 and pos < 512:
                code = language_step.trace(backend.cfg, 0, dict(m=language.image.descriptors(0),
                    hidden=tensor(language.hidden_address, 1, language.spec.hidden),
                    logits=tensor(language.logits_address, 1, language.spec.vocab),
                    position=pos, rows=1, head=False)).finish()
            else:
                code = decoder_body.trace(backend.cfg, 0, dict(m=language.image.descriptors(0),
                    hidden=tensor(language.hidden_address, 1, language.spec.hidden), position=pos,
                    rows=rows, mask=language.prefill_mask), fit='best' if rows > 2 else 'next').finish()
            (config['decoder'] if rows == 1 else config['prefill']).append(backend.program(code))
        if pos % 128 == 0:
            print('COMPILED_POSITION', pos, flush=True)
    for key, value in vectors.items():
        index, rows, code, one = value
        config['vectors'].append(dict(key=key, rows=rows, code=code, one=one))
    config['image_bytes'] = backend.next
    # Model parameter names are used only by generated C and the build.
    config['params'] = params
    (out/'config.json').write_text(json.dumps(config, indent=2)+'\n')
    language.close()
    backend.close()
    print('BOARD_IMAGE_COMPLETE', config['image_bytes'], flush=True)
    from .board_audio_firmware import build_firmware
    build_firmware(out, profile, args.workspace)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=DEFAULT_BOARD_OUT)
    parser.add_argument('--profile', type=Path, default=DEFAULT_VOICE_OUT)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--workspace', type=Path, default=DEFAULT_WORKSPACE)
    parser.add_argument('--firmware-only', action='store_true')
    args = parser.parse_args()
    if args.firmware_only:
        from .board_audio_firmware import build_firmware
        build_firmware(args.out, args.profile, args.workspace)
    else:
        build(args)


if __name__ == '__main__':
    main()
