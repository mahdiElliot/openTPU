"""Build the existing PARS speech C export with openTPU projection dispatch."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCE = ROOT.parent / 'PARS'
DEFAULT_OUT = ROOT / 'build/zu3eg/lfm25_audio_20261208'
DEFAULT_VOICE_OUT = DEFAULT_OUT / 'voice_40s'
VOICE_CODEC_FRAMES = 500


def replace_nbits(header):
    start = header.index('static inline void pars_ms_nbits(')
    opening = header.index('{', start)
    depth, end = 1, opening + 1
    while depth:
        if header[end] == '{':
            depth += 1
        elif header[end] == '}':
            depth -= 1
        end += 1
    declaration = ('extern void otpu_audio_nbits(float *, const float *, const uint8_t *, '
                   'const float *, const void *, const float *, int, int, int, int, int, int);\n')
    body = ('{\n    otpu_audio_nbits(output,input,weights,scales,zero,bias,rows,k,cols,bits,block,zero_format);\n'
            '    ++pars_ms_call_count;\n}')
    return header[:start] + declaration + header[start:opening] + body + header[end:]


def offload_depth_head(code):
    name = 'FUNC_PREFIX void node_depthformer__body__logits('
    start = code.index(name)
    opening = code.index('{', start)
    depth, end = 1, opening + 1
    while depth:
        if code[end] == '{':
            depth += 1
        elif code[end] == '}':
            depth -= 1
        end += 1
    declaration = 'extern void otpu_audio_f32(float *, const float *, const float *, int, int, int);\n'
    body = '{\n    otpu_audio_f32((float*)Y,(const float*)A,(const float*)B,1,1024,2049);\n}'
    return code[:start] + declaration + code[start:opening] + body + code[end:]


def optimize_detokenizer(code, window=30):
    """Compute only the causal local attention entries consumed by the graph."""
    pattern = re.compile(r'FUNC_PREFIX void (node_detokenizer[^ (]+)\(\s*([^\n]+)\)\s*\{')
    replacements = []
    for match in pattern.finditer(code):
        name, args = match[1], match[2]
        scores = name.endswith('_attn_scores')
        if not scores and not name.endswith('_attn_attn_out'):
            continue
        shapes = {k: [int(n) for n in re.findall(r'\d+', shape)]
                  for k, shape in re.findall(r'\b(A|B|Y)((?:\[\d+\])+)', args)}
        if set(shapes) != {'A', 'B', 'Y'} or any(len(s) != 4 or s[0] != 1 for s in shapes.values()):
            raise RuntimeError('Unexpected detokenizer attention signature')
        heads, time, columns = shapes['Y'][1:]
        reduction = shapes['A'][-1]
        opening, depth, end = match.end() - 1, 1, match.end()
        while depth:
            if code[end] == '{': depth += 1
            elif code[end] == '}': depth -= 1
            end += 1
        prefix = 'extern int otpu_audio_detokenizer_limit(int);\nextern int otpu_audio_detokenizer_enabled(void);\n'
        body = '{\n'
        body += '    if(!otpu_audio_detokenizer_enabled()) {\n' + code[opening + 1:end - 1] + '\n        return;\n    }\n'
        body += f'    int valid=otpu_audio_detokenizer_limit({time});\n'
        body += f'    memset(Y,0,{heads}u*{time}u*{columns}u*sizeof(float));\n'
        body += f'    for(int h=0;h<{heads};++h) for(int r=0;r<valid;++r) {{\n'
        body += f'        int first=r>={window} ? r-{window}+1 : 0;\n'
        body += ('        for(int c=first;c<=r;++c) {\n' if scores else
                 f'        for(int c=0;c<{columns};++c) {{\n')
        body += '            double sum=0;\n'
        body += (f'            for(int j=0;j<{reduction};++j)\n' if scores else
                 '            for(int j=first;j<=r;++j)\n')
        body += '                sum+=(double)A[0][h][r][j]*(double)B[0][h][j][c];\n'
        body += '            Y[0][h][r][c]=(float)sum;\n        }\n    }\n}'
        replacements.append((match.start(), end, prefix + code[match.start():opening] + body))
    if len(replacements) != 6:
        raise RuntimeError(f'Expected six local attention matrices, found {len(replacements)}')
    for first, last, value in reversed(replacements):
        code = code[:first] + value + code[last:]
    return code


def build_streaming_detokenizer(directory):
    """Compile the causal decoder against the existing generated parameter map."""
    directory = Path(directory).resolve()
    profile = json.loads((directory / 'interface.json').read_text())['profile']
    rows = profile['codec_frames'] * 6
    output = directory / 'model_streaming.so'
    temporary = output.with_suffix('.tmp.so')
    tools = Path(__file__).resolve().parent
    code = (f'#define OTPU_AUDIO_STREAM_ROWS {rows}\n'
            '#include "model.c"\n#include "audio_detokenizer.c"\n')
    try:
        subprocess.run(['cc', '-std=c11', '-O2', '-ffp-contract=off', '-Wall', '-Wextra', '-Werror',
                        '-fPIC', '-shared', '-I' + str(directory / 'include'),
                        '-I' + str(directory), '-I' + str(tools), '-x', 'c', '-',
                        str(tools / 'audio_accel.c'), '-lm', '-o', str(temporary)],
                       input=code, text=True, check=True)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--prepared', type=Path,
                        help='reuse an explicitly prepared C-profile directory')
    parser.add_argument('--mel-frames', type=int, default=512)
    parser.add_argument('--codec-frames', type=int, default=128)
    parser.add_argument('--cache-capacity', type=int, default=512)
    options = parser.parse_args()
    source, out = options.source.resolve(), options.out.resolve()
    bundle = source / 'build/lfm25_audio_1_5b_q4'
    out.mkdir(parents=True, exist_ok=True)
    prepared = options.prepared or out / 'prepared'
    if options.prepared is None:
        subprocess.run([str(bundle / 'export-env/bin/python'), '-u',
            str(source / 'projects/lfm25_audio/prepare_c.py'),
            '--model', str(bundle / 'model.onnx'), '--output', str(prepared),
            '--mel-frames', str(options.mel_frames), '--embedding-tokens', '128',
            '--cache-capacity', str(options.cache_capacity),
            '--codec-frames', str(options.codec_frames)], check=True)
    c_source, parameters = out / 'model.c', out / 'model.bin'
    with c_source.open('w') as code, (out / 'export.log').open('w') as log:
        subprocess.run([str(source / 'onnx2c/build/onnx2c'), '--c-path', str(parameters),
                        str(prepared / 'model_for_c.onnx')], stdout=code, stderr=log, check=True)
    shutil.copy2(c_source, out / 'model_cpu.c')
    c_source.write_text(optimize_detokenizer(offload_depth_head(c_source.read_text())))
    include = out / 'include/llrt'
    include.mkdir(parents=True, exist_ok=True)
    original = bundle / 'c/include/llrt/microsoft_ops.h'
    (include / 'microsoft_ops.h').write_text(replace_nbits(original.read_text()))
    shutil.copy2(prepared / 'interface.json', out / 'interface.json')
    shutil.copy2(bundle / 'export_manifest.json', out / 'export_manifest.json')
    reference_include = out / 'reference_include/llrt'
    reference_include.mkdir(parents=True, exist_ok=True)
    shutil.copy2(original, reference_include / 'microsoft_ops.h')
    print('Compiling the C model with openTPU matrix callbacks...', flush=True)
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fPIC', '-shared', '-I' + str(out / 'include'), str(c_source),
                    str(ROOT / 'tools/zu3eg/audio_accel.c'), '-lm', '-o', str(out / 'model_opentpu.so')],
                   check=True)
    build_streaming_detokenizer(out)
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-fPIC', '-shared', '-I' + str(out / 'reference_include'), str(out / 'model_cpu.c'),
                    '-lm', '-o', str(out / 'model_cpu.so')], check=True)
    report = {'source': str(bundle), 'profile': json.loads((out / 'interface.json').read_text())['profile'],
              'weighted_projections': 'physical openTPU MXU through otpu_audio_nbits',
              'cpu_projection_fallback': False,
              'hybrid_operations': ['convolutions', 'normalizations', 'attention control',
                                    'elementwise operations', 'mel preprocessing', 'inverse STFT'],
              'model_parameters_sha256': file_sha256(parameters)}
    (out / 'build.json').write_text(json.dumps(report, indent=2) + '\n')
    print('AUDIO_BUILD_COMPLETE', out, flush=True)


def file_sha256(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(8 << 20), b''):
            value.update(block)
    return value.hexdigest()


if __name__ == '__main__':
    main()
