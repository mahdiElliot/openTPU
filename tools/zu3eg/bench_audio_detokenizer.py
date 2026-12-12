"""Compare optimized synthesis with the saved original C graph on the FPGA."""
import argparse
import ctypes as C
import importlib.util
import json
from pathlib import Path
import time

import numpy as np

from .audio_runtime import AudioModel, NBITS_CALLBACK, FLOAT_CALLBACK
from .build_audio import DEFAULT_OUT, DEFAULT_SOURCE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--codes', type=Path, default=DEFAULT_OUT / 'optimization/native_speech.codes.npy')
    args = parser.parse_args()
    owner = AudioModel(args.directory, args.source, optimized=True, native_decoder=False, native_depth=False)
    spec = importlib.util.spec_from_file_location('legacy_adapter', args.source / 'projects/lfm25_audio/c_runtime.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    legacy = module.CAudioModel(args.directory / 'optimization/legacy_c/model_opentpu.so',
                               args.directory / 'model.bin', args.directory / 'export_manifest.json')
    # Both graphs address the same immutable parameter map and resident matrices.
    legacy.weights = np.asarray(owner.model.weights)
    legacy.lib.otpu_set_matrix_callback.argtypes = [NBITS_CALLBACK]
    legacy.lib.otpu_set_matrix_callback(owner.nbits_callback)
    legacy.lib.otpu_set_float_callback.argtypes = [FLOAT_CALLBACK]
    legacy.lib.otpu_set_float_callback(owner.float_callback)
    codes = np.load(args.codes).T[None]
    report = {}
    try:
        owner.stage = 'detokenizer'
        owner.optimized = False
        begin = time.perf_counter()
        expected = legacy.component('detokenizer').run(['stft_features'], {'audio_codes': codes})[0]
        report['baseline_cold_seconds'] = time.perf_counter() - begin
        begin = time.perf_counter()
        expected = legacy.component('detokenizer').run(['stft_features'], {'audio_codes': codes})[0]
        report['baseline_warm_seconds'] = time.perf_counter() - begin
        owner.optimized = True
        before = dict(owner.backend.metrics)
        begin = time.perf_counter()
        actual = owner.component('detokenizer').run(['stft_features'], {'audio_codes': codes})[0]
        report['optimized_seconds'] = time.perf_counter() - begin
        report['different_words'] = int(np.count_nonzero(expected.view('<u4') != actual.view('<u4')))
        report['device_runs'] = owner.backend.metrics['device_runs'] - before['device_runs']
        report['passed'] = report['different_words'] == 0
        (args.directory / 'optimization/detokenizer_check.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2), flush=True)
        if not report['passed']:
            raise RuntimeError('Synthesis optimization changed the valid output')
    finally:
        legacy.close()
        owner.close()


if __name__ == '__main__':
    main()
