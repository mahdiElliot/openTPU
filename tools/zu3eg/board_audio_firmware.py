"""Build the Arm speech service against the standalone Ethernet BSP."""
import json
import hashlib
import ipaddress
import math
import os
from pathlib import Path
import re
import subprocess
import unicodedata

import numpy as np

from .board_audio_build import ImageBackend, NODE_RE, compact_activation_sizes, function_end, offload_speech_nodes
from .board_audio_kernels import rotate_heads
from .audio_matmul import tensor
from .build_ethernet import TOOLS
from .jtag import ROOT, DDR_BASE
from .build_audio import file_sha256
from opentpu.llm.lfm2 import Spec
from opentpu.llm.qwen3 import rope_tables


def tokenizer_data(backend, config, profile):
    path = ROOT.parent / 'PARS/build/lfm25_audio_1_5b_q4/weights/tokenizer.json'
    tokenizer = json.loads(path.read_text())
    vocab = tokenizer['model']['vocab']
    byte_list = list(range(33, 127)) + list(range(161, 173)) + list(range(174, 256))
    other = [b for b in range(256) if b not in byte_list]
    encode = {b: chr(b) for b in byte_list}
    encode.update({b: chr(256 + i) for i, b in enumerate(other)})
    decode = {c: b for b, c in encode.items()}
    raw, offsets, lengths = bytearray(), [0] * 65536, [0] * 65536
    special = {x['id'] for x in tokenizer['added_tokens'] if x['special']}
    for word, index in vocab.items():
        if index in special:
            continue
        value = bytes(decode[c] for c in word)
        offsets[index], lengths[index] = len(raw), len(value)
        raw.extend(value)
    merges = np.full((1 << 18, 4), 0xffffffff, '<u4')
    for rank, (a, b) in enumerate(tokenizer['model']['merges']):
        i, j = vocab[a], vocab[b]
        h = ((i * 0x9e3779b1) ^ (j * 0x85ebca6b)) & ((1 << 18) - 1)
        while merges[h, 0] != 0xffffffff:
            h = (h + 1) & ((1 << 18) - 1)
        merges[h] = i, j, vocab[a + b], rank
    categories = []
    start, previous = 0, None
    for cp in range(0x110001):
        kind = 0 if cp == 0x110000 else 1 if unicodedata.category(chr(cp))[0] == 'L' else 2 if unicodedata.category(chr(cp))[0] == 'N' else 3 if chr(cp).isspace() else 0
        if kind != previous:
            if previous:
                categories.append((start, cp - 1, previous))
            start, previous = cp, kind
    config['tokenizer'] = dict(
        raw=backend.append(np.frombuffer(raw, np.uint8)),
        offsets=backend.append(np.asarray(offsets, '<u4')),
        lengths=backend.append(np.asarray(lengths, '<u2')),
        bytes=backend.append(np.asarray([vocab[encode[b]] for b in range(256)], '<u4')),
        merges=backend.append(merges),
        categories=backend.append(np.asarray(categories, '<u4')),
        category_count=len(categories))
    # These tables reproduce the UI's existing Slaney mel frontend.
    def hz_mel(hz):
        return hz / (200 / 3) if hz < 1000 else 15 + math.log(hz / 1000) / (math.log(6.4) / 27)
    def mel_hz(mel):
        return mel * (200 / 3) if mel < 15 else 1000 * math.exp((mel - 15) * math.log(6.4) / 27)
    points = np.array([mel_hz(m) for m in np.linspace(hz_mel(0), hz_mel(8000), 130)])
    frequencies = np.arange(257) * 16000 / 512
    filters = []
    for i in range(128):
        row = np.maximum(0, np.minimum((frequencies - points[i]) / (points[i + 1] - points[i]),
                                     (points[i + 2] - frequencies) / (points[i + 2] - points[i + 1])))
        filters.append(row * 2 / (points[i + 2] - points[i]))
    config['mel_filters'] = backend.append(np.asarray(filters, '<f4'))
    spec = Spec.from_hf(profile/'native_lfm2_r4')
    config['rope'] = backend.append(np.asarray([np.stack(rope_tables(spec, pos))
        for pos in range(config['profile']['cache_capacity'])], '<f4'))


def offload_convolutions(source, backend, config):
    params = config['params']
    replacements = []
    for match in NODE_RE.finditer(source):
        if match[1] != 'Conv' or not match[2].startswith('node_speech'):
            continue
        opening, end = match.end() - 1, function_end(source, match.end() - 1)
        args = re.findall(r'(?:const )?float (\w+)((?:\[\d+\])+)', match[3])
        shapes = [list(map(int, re.findall(r'\d+', dims))) for _, dims in args]
        if len(shapes) != 4:
            raise ValueError(f'Unexpected convolution {match[2]}')
        xs, ws, _, ys = shapes
        if len(xs) == 3:
            xs, ws, ys = xs + [1], ws + [1], ys + [1]
        body = source[opening:end]
        def attr(name, default):
            m = re.search(name + r': ([\d -]+)', body)
            return list(map(int, m[1].split())) if m else default
        strides, pads = attr('strides', [1, 1]), attr('pads', [0, 0, 0, 0])
        if len(strides) == 1:
            strides.append(1)
        group = attr('group', [1])[0]
        kh, kw = ws[-2:]
        if group != xs[1] or ys[1] != xs[1]:
            call = re.search(r'\b' + match[2] + r'\((.*?)\);', source[end:], re.S)
            names = re.findall(r't\.(\w+)', call[1])
            weights = params[names[0]]
            backend.file.flush()
            value = np.memmap(backend.file.name, '<f4', 'r', offset=weights['address'], shape=(ys[1], xs[1] * kh * kw))
            matrix = backend.cache(('conv', names[0]), value, 'int8')
            programs = [backend.program(backend.compile(matrix, r)[0]) for r in range(1, 7)]
            config['matrices'].append(dict(source=weights['address'], k=matrix.k, n=matrix.n, programs=programs))
            del value
        values = (xs[1], xs[2], xs[3], ys[1], ys[2], ys[3], kh, kw,
                  strides[0], strides[1], pads[0], pads[1] if len(xs) == 4 and len(pads) > 2 else 0, group)
        names = [a[0] for a in args]
        replacement = '\n board_conv(' + ','.join(f'(const float*){n}' if i < 3 else f'(float*){n}' for i, n in enumerate(names))
        replacement += ',' + ','.join(map(str, values)) + ');\n'
        replacements.append((opening + 1, end - 1, replacement))
    for a, b, value in reversed(replacements):
        source = source[:a] + value + source[b:]
    return source


def build_firmware(out, profile, workspace):
    out, profile, workspace = map(lambda p: Path(p).resolve(), (out, profile, workspace))
    config = json.loads((out/'config.json').read_text())
    backend = ImageBackend.__new__(ImageBackend)
    # Reuse the verified matrix compiler while appending to the prepared image.
    from .audio_matmul import MatrixBackend
    from .audio_matmul import TARGET
    MatrixBackend.__init__(backend, isa=True, memory_bytes=1, kernel='resident')
    backend.file = (out/'image.bin').open('r+b')
    backend.limit, backend.next = 0x6d000000, config['image_bytes']
    backend.input_address, backend.output_address = config['input'], config['output']
    source = (out/'graph.c').read_text()
    source = compact_activation_sizes(source)
    source = re.sub(r'(    void\* acts_memory = [^\n]+;)',
                    r'\1\n    if (!acts_memory) { board_memory_error(); return; }', source)
    vectors = {tuple(v['key']): (i, v['rows'], v['code'], v['one']) for i, v in enumerate(config['vectors'])}
    fake = []
    for op, cols, mode in [('RMSNorm', 512, 'column'), ('RMSNorm', 32, 'column'),
                            ('Add', 512, 'full'), ('Mul', 2304, 'full'),
                            ('Sigmoid', 2304, 'none'), ('Mul', 512, 'scalar'),
                            ('Dot', 9, 'column'), ('Dot', 41, 'column'),
                            ('Dot', 3, 'column'), ('Softmax', 30, 'none'),
                            ('Mul', 30, 'scalar'), ('Add', 256, 'column'),
                            ('Add', 1282, 'column')]:
        rows = 64 if op == 'Dot' or (op == 'RMSNorm' and cols == 32) else 2 if cols == 30 else 8
        b = ',const float B[1]' if mode == 'scalar' else f',const float B[{cols}]' if mode == 'column' else f',const float B[8][{cols}]' if mode == 'full' else ''
        output_cols = 1 if op == 'Dot' else cols
        fake.append(f'/*\n * Operand: {op}\n */\n FUNC_PREFIX void node_speech_fake_{op}_{cols}(const float A[{rows}][{cols}]{b},float Y[{rows}][{output_cols}]) {{}}')
    for m, k, n in ((2, 32, 30), (2, 30, 32)):
        fake.append(f'/*\n * Operand: MatMul\n */\n FUNC_PREFIX void node_speech_fake_mm_{k}_{n}(const float A[1][2][{k}],const float B[1][{k}][{n}],float Y[1][2][{n}]) {{}}')
    source = offload_speech_nodes(source + '\n' + '\n'.join(fake), backend, vectors)
    source = offload_convolutions(source, backend, config)
    config['vectors'] = [dict(key=k, rows=v[1], code=v[2], one=v[3]) for k, v in vectors.items()]
    config['rotate'] = {}
    from opentpu.compiler import Tensor, Affine
    for heads in (8, 16):
        code = rotate_heads.trace(backend.cfg, 0, dict(
            x=tensor(backend.input_address, heads, 32),
            cosine=Tensor(Affine(backend.input_address + (256 << 10)), (16,), (1,)),
            sine=Tensor(Affine(backend.input_address + (256 << 10) + 128), (16,), (1,)),
            out=tensor(backend.output_address, heads, 32), heads=heads)).finish()
        config['rotate'][str(heads)] = backend.program(code)
    tokenizer_data(backend, config, profile)
    from .board_audio_schedule import append_schedules
    append_schedules(backend, config)
    config['image_bytes'] = backend.next
    if backend.next >= backend.limit:
        raise MemoryError('Onboard image exceeds DDR')
    backend.close()
    config['image_sha256'] = file_sha256(out/'image.bin')
    config['execution_placement'] = {
        'PL': ['language layers', 'depthformer layers', 'learned projections',
               'speech convolutions', 'normalization', 'relative attention products and softmax',
               'detokenizer convolutions and attention', 'SwiGLU'],
        'PS': ['audio resampling and STFT', 'mel preprocessing', 'byte BPE tokenization',
               'embedding lookup and dequantization', 'tensor layout and masks',
               'Erf', 'generation scheduling and sampling'],
        'PC': ['inverse STFT and waveform reconstruction', 'PCM conversion and phrase boundaries',
               'microphone and speaker I/O', 'text entry and display', 'saving recordings and replies']
    }
    (out/'graph_board.c').write_text(source)
    (out/'deployment.json').write_text(json.dumps(config, indent=2)+'\n')
    emit_header(out, config)
    compile_firmware(out, profile, workspace)


def emit_header(out, config):
    def program(p):
        return '{%dU,%dU}' % tuple(p)
    lines = ['#ifndef OTPU_BOARD_CONFIG_H', '#define OTPU_BOARD_CONFIG_H', '#include <stdint.h>',
             'typedef struct {uint32_t address, count;} BoardProgram;',
             'typedef struct {uint32_t source,k,n; BoardProgram programs[6];} BoardMatrix;',
             'typedef struct {int rows; BoardProgram code;} BoardBatch;',
             'typedef struct {int rows,cols,mode,reduced; BoardProgram code,one; const BoardBatch *batches; int count;} BoardVector;',
             'typedef struct {uint32_t source; BoardProgram programs[4];} BoardMLP;']
    constants = dict(INPUT=config['input'], OUTPUT=config['output'], IMAGE_BYTES=config['image_bytes'],
        CAPACITY=config['profile']['cache_capacity'], CODEC_FRAMES=config['profile']['codec_frames'],
        LANGUAGE_HIDDEN=config['language_hidden'], LANGUAGE_LOGITS=config['language_logits'],
        DEPTH_BASE=config['depth_base'], DEPTH_HIDDEN=config['depth_hidden'], DEPTH_LOGITS=config['depth_logits'],
        DEPTH_NORMS=config['arrays']['depth_norms'], DEPTH_EMBEDDINGS=config['arrays']['depth_embeddings'],
        DEPTH_BIAS=config['arrays']['depth_bias'], MEL_FILTERS=config['mel_filters'], ROPE=config['rope'],
        STAGING_STRIDE=config['staging_stride'])
    for key, value in config['tokenizer'].items():
        constants['TOKEN_'+key.upper()] = value
    for key, value in config['language_io'].items():
        constants['LANGUAGE_IO_'+key.upper()] = value
    for key, value in config['depth_io'].items():
        constants['DEPTH_IO_'+key.upper()] = value
    for key, value in constants.items():
        lines.append(f'#define BOARD_{key} {value}U')
    for name, rows in (('decoder_programs', config['decoder']), ('prefill_programs', config['prefill']),
                       ('depth_programs', config['depth_scheduled_programs']),
                       ('decoder_head_programs',config['decoder_with_head']),
                       ('prefill_head_programs',config['prefill_with_head']),
                       ('attention_programs',config['fused_attention']),
                       ('convolution_programs',config['fused_convolution'])):
        lines.append('static const BoardProgram '+name+'[] = {'+','.join(map(program,rows))+'};')
    for name, value in (('head_program', config['language_head']), ('depth_projection', config['depth_projection_direct']),
                        ('rotate8', config['rotate']['8']), ('rotate16', config['rotate']['16'])):
        lines.append('static const BoardProgram '+name+' = '+program(value)+';')
    lines.append('static const uint32_t state_regions[][2] = {'+','.join('{%dU,%dU}' % tuple(r) for r in config['state'])+'};')
    lines.append('static const BoardMatrix matrices[] = {'+','.join(
        '{%dU,%dU,%dU,{%s}}' % (m['source'],m['k'],m['n'],','.join(map(program,m['programs'])))
        for m in config['matrices'])+'};')
    modes = {'none': 0, 'scalar': 1, 'column': 2, 'row': 3, 'full': 4}
    for i,v in enumerate(config['vectors']):
        lines.append(f'static const BoardBatch vector_batches_{i}[] = {{'+','.join(
            '{%d,%s}' % (rows,program(code)) for rows,code in v['batches'])+'};')
    lines.append('static const BoardVector vectors[] = {'+','.join(
        '{%d,%d,%d,%d,%s,%s,vector_batches_%d,%d}' % (v['rows'], 0 if v['key'][0]=='MatMul' else v['key'][1],
          modes.get(v['key'][2],0), v['key'][0] in ('ReduceMean','Dot'), program(v['code']),program(v['one']),i,len(v['batches']))
        for i,v in enumerate(config['vectors']))+'};')
    lines.append('static const BoardMLP mlp_programs[] = {'+','.join(
        '{%dU,{%s}}' % (v['source'],','.join(map(program,v['programs'])))
        for v in config['fused_mlp'])+'};')
    for i,v in enumerate(config['vectors']):
        key='_'.join(map(str,v['key'])).upper()
        lines.append(f'#define BV_{key} {i}')
    lines.append('#endif')
    (out/'board_config.h').write_text('\n'.join(lines)+'\n')


def compile_firmware(out, profile, workspace):
    bsp = workspace/'myir_runtime/psu_cortexa53_0/standalone_domain/bsp/psu_cortexa53_0'
    env = {**os.environ, 'PATH': str(TOOLS)+':'+os.environ['PATH']}
    env.pop('LD_PRELOAD', None)
    tools = ROOT/'tools/zu3eg'
    board = ROOT/'boards/mys-zu3eg/ethernet'
    identity = hashlib.sha256((board/'main.c').read_bytes()+(board/'platform.c').read_bytes()
        +(board/'audio_board.c').read_bytes()+(board/'monitor.c').read_bytes()
        +(board/'audio_board.h').read_bytes()+(out/'board_config.h').read_bytes()
        +(out/'graph_board.c').read_bytes()+(tools/'audio_detokenizer.c').read_bytes()).digest()
    firmware_id = int.from_bytes(identity[:4], 'little')
    deployment = json.loads((out/'deployment.json').read_text())
    deployment['firmware_id'] = firmware_id
    main=(board/'main.c').read_text()
    def address(name):
        match=re.search(r'IP4_ADDR\(&'+name+r',\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)',main)
        if match is None:raise ValueError(f'Missing static IPv4 setting {name}')
        return '.'.join(match.groups())
    deployment['network']=dict(board_address=address('ipaddr'),host_address=address('gw'),
        netmask=address('netmask'),prefix_length=ipaddress.IPv4Network('0.0.0.0/'+address('netmask')).prefixlen,port=8020)
    deployment['default_waveform_reconstruction'] = 'PC'
    placement = deployment.get('execution_placement',{})
    placement['PS'] = [x for x in placement.get('PS',[]) if x not in ('inverse STFT','PCM conversion')]
    placement['PC'] = ['inverse STFT and waveform reconstruction','PCM conversion and phrase boundaries',
                       'microphone and speaker I/O','text entry and display','saving recordings and replies']
    deployment['execution_placement'] = placement
    (out/'deployment.json').write_text(json.dumps(deployment,indent=2)+'\n')
    code = '#include "audio_board.h"\n#include "board_config.h"\n#include "graph_board.c"\n#define OTPU_AUDIO_STREAM_ROWS 3000\n#include "audio_detokenizer.c"\n#include "audio_board.c"\n'
    # The board versions execute the detokenizer's vector work in PL.
    detok = (tools/'audio_detokenizer.c').read_text()
    for name, body in {
        'rms_norm': 'board_rms(y,x,w,rows,width,epsilon);',
        'rotate': 'board_rotate(x,heads,cosine,sine);',
        'convolve': 'board_short_conv(y,projected,previous,weights,rows,position);',
        'attend': 'board_attention(y,q,k,v,past_keys,past_values,layer->q_norm,layer->k_norm,layer->cosine,layer->sine,rows,position);'
    }.items():
        start = re.search(r'static void '+name+r'\(.*?\)\s*\{',detok,re.S)
        end = function_end(detok,start.end()-1)
        body = '(void)epsilon; '+body if name == 'rms_norm' else body
        detok = detok[:start.end()]+body+detok[end-1:]
    detok = detok.replace('for (size_t j = 0; j < hidden; ++j)\n            x[j] = norm[j] + x[j];',
        'board_vector(BV_ADD_512_FULL,norm,x,x,rows);')
    start = detok.index('        for (int j = 0; j < HIDDEN; ++j) {',detok.index('for (int c = 0; c < count;'))
    end = function_end(detok,detok.index('{',start))
    detok = detok[:start]+'''        memset(frame,0,HIDDEN*sizeof(float));
        for (int book=0;book<CODEBOOKS;++book) {
            size_t at=codes[c*CODEBOOKS+book]+P(codebook_offsets)[book];
            board_vector(BV_ADD_512_FULL,frame,P(emb_weight)+at*HIDDEN,frame,1);
        }
        const float mean=1.0f/CODEBOOKS;
        board_vector(BV_MUL_512_SCALAR,frame,&mean,frame,1);
'''+detok[end:]
    # Fused attention owns Q/K RMSNorm and RoPE. Fused MLP preserves each
    # original 1024-column activation quantizer and the residual's FP32 order.
    detok = detok.replace('            rms_norm(q, q, l->q_norm, rows * HIDDEN / HEAD, HEAD, epsilon);\n','')
    detok = detok.replace('            rms_norm(k, k, l->k_norm, rows * KV / HEAD, HEAD, epsilon);\n','')
    sw = detok.index('        rms_norm(norm, x, l->ffn_norm, rows, HIDDEN, epsilon);')
    end = detok.index('        board_vector(BV_ADD_512_FULL,norm,x,x,rows);',sw)
    end += len('        board_vector(BV_ADD_512_FULL,norm,x,x,rows);')
    detok = detok[:sw]+'        board_mlp(x,l->w1.weights,rows);'+detok[end:]
    detok = re.sub(r'    for \(int row = 0; row < rows; \+\+row\)\n        for \(int j = 0; j < FEATURES; \+\+j\)\n            output\[row \* FEATURES \+ j\] \+= P\(lin_bias\)\[j\];',
        '    board_vector(BV_ADD_1282_COLUMN,output,P(lin_bias),output,rows);',detok)
    (out/'audio_detokenizer.c').write_text(detok)
    (out/'audio_firmware.c').write_text(code)
    linker = (board/'lscript.ld').read_text().replace('0xA000;', '0x100000;').replace('0x800000;', '0x0C800000;')
    (out/'lscript.ld').write_text(linker)
    objects=[]
    for name, src in [('main', board/'main.c'), ('platform', board/'platform.c'),
                      ('monitor', board/'monitor.c'), ('audio', out/'audio_firmware.c')]:
        obj = out/(name+'.o')
        subprocess.run([str(TOOLS/'aarch64-none-elf-gcc'), '-std=gnu11','-O2','-g','-Wall',
            '-ffunction-sections','-fdata-sections','-ffp-contract=off','-DOTPU_BOARD_AUDIO=1',
            '-DBOARD_FIRMWARE_ID='+str(firmware_id)+'U',
            '-I'+str(bsp/'include'),'-I'+str(workspace/'monitor/src'),'-I'+str(out),'-I'+str(board),'-I'+str(tools),
            '-I'+str(profile/'include'),'-c',str(src),'-o',str(obj)],env=env,check=True)
        objects.append(str(obj))
    subprocess.run([str(TOOLS/'aarch64-none-elf-gcc'), '-Wl,--gc-sections,-T,'+str(out/'lscript.ld'),
        '-L'+str(bsp/'lib'),'-o',str(out/'monitor.elf'),*objects,
        '-Wl,--start-group','-lxil','-llwip4','-lm','-lgcc','-lc','-Wl,--end-group'],env=env,check=True)
    print('BOARD_FIRMWARE_COMPLETE',out/'monitor.elf',flush=True)
