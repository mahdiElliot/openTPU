"""Check captured physical native decoder/depthformer outputs against the ISA."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from opentpu import target as T
from opentpu.isasim import Machine
from opentpu.llm import lfm2 as L
from opentpu.llm.qwen3 import rope_tables
from .audio_matmul import MatrixBackend, TARGET, align, tensor
from .audio_native import language_cache_directory, language_capacity, language_step, NativeDepth
from .build_audio import DEFAULT_OUT, DEFAULT_SOURCE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, default=DEFAULT_OUT / 'optimization/native2')
    parser.add_argument('--directory', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    args = parser.parse_args()
    captures = np.load(args.profile / 'outputs.npz')
    cfg = T.config(TARGET)
    profile = json.loads((args.profile / 'result.json').read_text())
    rows = profile.get('native_rows', 2)
    head_format = profile.get('native_head_format', 'int8')
    cache = language_cache_directory(args.directory, rows, head_format)
    spec = L.Spec.from_hf(cache)
    shape = json.loads((args.directory / 'interface.json').read_text())['profile']
    capacity = language_capacity(cfg, shape['cache_capacity'])
    image = spec.image(cfg, capacity, rows=rows, wformat='int4', head_format=head_format)
    hidden = align(image.nbytes)
    logits = hidden + 4 * spec.hidden
    end = logits + 4 * spec.vocab
    reference = Machine(replace(cfg, DRAM_BYTES=align(end)), [[]],
                        [np.fromfile(cache / 'image.bin', np.uint8)])
    memory = reference.slices[0].dram
    checks = []
    for position, name in enumerate(['cold'] + [f'{i}' for i in range(4)]):
        data = captures['input'].astype('<f4')
        memory[image.io['x']:image.io['x'] + data.nbytes] = data.view(np.uint8)
        cosine, sine = rope_tables(spec, position)
        for key, value in [('cos', cosine), ('sin', sine)]:
            memory[image.io[key]:image.io[key] + value.nbytes] = value.view(np.uint8)
        program = language_step.trace(cfg, 0, dict(m=image.descriptors(0),
            hidden=tensor(hidden, 1, spec.hidden), logits=tensor(logits, 1, spec.vocab),
            position=position, rows=1, head=True)).finish()
        reference.load([program]).run(max_steps=1 << 36)
        expected_hidden = memory[hidden:logits].view('<f4')
        expected_logits = memory[logits:end].view('<f4')
        hkey, lkey = ('cold_hidden', 'cold_logits') if name == 'cold' else ('hidden_' + name, 'logits_' + name)
        differences = int(np.count_nonzero(expected_hidden.view('<u4') != captures[hkey].view('<u4')))
        differences += int(np.count_nonzero(expected_logits.view('<u4') != captures[lkey].view('<u4')))
        check = dict(component='language', position=position, different_words=differences)
        checks.append(check)
        print('NATIVE_ISA_CHECK', check, flush=True)
        if differences:
            raise RuntimeError('Native language board output differs from ISA')
    if 'prefill_input' in captures:
        for address, size in image.state_regions():
            memory[address:address + size] = 0
        data = captures['prefill_input'].astype('<f4')
        memory[image.io['x']:image.io['x'] + data.nbytes] = data.reshape(-1).view(np.uint8)
        for row in range(rows):
            for key, value in zip(('cos', 'sin'), rope_tables(spec, row)):
                address = image.io[key] + row * value.nbytes
                memory[address:address + value.nbytes] = value.view(np.uint8)
        program = language_step.trace(cfg, 0, dict(m=image.descriptors(0),
            hidden=tensor(hidden, 1, spec.hidden), logits=tensor(logits, 1, spec.vocab),
            position=0, rows=rows, head=True), fit='best' if rows > 2 else 'next').finish()
        reference.load([program]).run(max_steps=1 << 36)
        differences = int(np.count_nonzero(memory[hidden:logits].view('<u4') != captures['prefill_hidden'].view('<u4')))
        differences += int(np.count_nonzero(memory[logits:end].view('<u4') != captures['prefill_logits'].view('<u4')))
        check = dict(component='language_prefill', rows=rows, different_words=differences)
        checks.append(check)
        print('NATIVE_ISA_CHECK', check, flush=True)
        if differences:
            raise RuntimeError('Native language prefill differs from ISA')
    del reference, memory
    backend = MatrixBackend(isa=True, memory_bytes=1 << 30, kernel='resident')
    owner = SimpleNamespace(backend=backend, stage_metrics={})
    depth = NativeDepth(owner, args.source / 'build/lfm25_audio_1_5b_q4/weights', end)
    reference = Machine(replace(cfg, DRAM_BYTES=1 << 30), [[]], [np.zeros(0, np.uint8)])
    memory = reference.slices[0].dram
    memory[depth.base:depth.end] = backend.memory[depth.base:depth.end]
    for position in range(8):
        data = captures[f'depth_input_{position}'].view(np.uint8)
        memory[depth.base:depth.base + data.nbytes] = data
        reference.load([depth.programs[position][0]]).run(max_steps=1 << 36)
        actual = captures[f'depth_logits_{position}'].view('<u4')
        expected = memory[depth.logits_address:depth.end].view('<u4')
        differences = int(np.count_nonzero(expected != actual))
        check = dict(component='depthformer', position=position, different_words=differences)
        checks.append(check)
        print('NATIVE_ISA_CHECK', check, flush=True)
        if differences:
            raise RuntimeError('Native depthformer board output differs from ISA')
    (args.profile / 'isa_verification.json').write_text(json.dumps(dict(passed=True, checks=checks), indent=2) + '\n')


if __name__ == '__main__':
    main()
