"""Profile fixed LFM speech stages on the board without sampling a full reply."""
from __future__ import annotations

import argparse
import cProfile
import json
from pathlib import Path
import pstats
import time

import numpy as np

from .audio import Decoder, audio_frame, embed
from .audio_runtime import AudioModel
from .build_audio import DEFAULT_OUT, DEFAULT_SOURCE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT / 'optimization/profile_latest')
    parser.add_argument('--steps', type=int, default=4)
    parser.add_argument('--address', default='192.168.200.2')
    parser.add_argument('--baseline', action='store_true')
    parser.add_argument('--native-decoder', action='store_true')
    parser.add_argument('--native-depth', action='store_true')
    parser.add_argument('--generic-decoder', action='store_false', dest='native_decoder')
    parser.add_argument('--generic-depth', action='store_false', dest='native_depth')
    parser.set_defaults(native_decoder=True, native_depth=True)
    parser.add_argument('--native-rows', type=int, choices=(1, 2, 4), default=4)
    parser.add_argument('--native-head-format', choices=('int8', 'int4'), default='int8')
    args = parser.parse_args()
    if args.native_head_format == 'int4' and (not args.native_decoder or args.baseline):
        parser.error('--native-head-format int4 requires the native FPGA decoder')
    args.out.mkdir(parents=True, exist_ok=True)
    begin_load = time.perf_counter()
    model = AudioModel(args.directory, args.source, address=args.address, optimized=not args.baseline,
                       native_decoder=args.native_decoder and not args.baseline,
                       native_depth=args.native_depth and not args.baseline,
                       native_rows=args.native_rows, native_head_format=args.native_head_format)
    load_seconds = time.perf_counter() - begin_load
    decoder = Decoder(model)
    profiler = cProfile.Profile()
    results, arrays = {}, {}

    def measure(name, fn):
        before = dict(model.backend.metrics)
        begin = time.perf_counter()
        profiler.enable()
        try:
            result = fn()
        finally:
            profiler.disable()
        results[name] = {'seconds': time.perf_counter() - begin,
                         'metrics': {k: v - before.get(k, 0) for k, v in model.backend.metrics.items()
                                     if k != 'core_khz'}}
        print(name, json.dumps(results[name]), flush=True)
        (args.out / 'progress.json').write_text(json.dumps(results, indent=2) + '\n')
        return result

    try:
        embedded = embed(model, [1])[0]
        arrays['input'] = embedded
        logits, hidden = measure('cold_decoder', lambda: decoder.step(embedded))
        arrays['cold_logits'], arrays['cold_hidden'] = logits, hidden
        for step in range(args.steps):
            logits, hidden = measure(f'warm_decoder_{step}', lambda: decoder.step(embedded))
            arrays[f'logits_{step}'], arrays[f'hidden_{step}'] = logits, hidden
        if model.native_decoder is not None:
            model.native_decoder.reset()
            decoder.position = 0
            prefill = np.repeat(embedded[None], args.native_rows, axis=0)
            logits, hidden = measure('native_prefill', lambda: decoder.rows(prefill))
            arrays['prefill_input'], arrays['prefill_logits'], arrays['prefill_hidden'] = prefill, logits, hidden
        codes = measure('cold_audio_frame', lambda: audio_frame(model, hidden, np.random.default_rng(42)))
        arrays['cold_codes'] = codes
        if model.native_depth is not None:
            model.native_depth.capture = True
        arrays['warm_codes'] = measure('warm_audio_frame',
                             lambda: audio_frame(model, hidden, np.random.default_rng(42)))
        if model.native_depth is not None:
            arrays.update(model.native_depth.captured)
        np.savez(args.out / 'outputs.npz', **arrays)
        (args.out / 'result.json').write_text(json.dumps({'measurements': results, 'model_load_seconds': load_seconds,
             'native_rows': args.native_rows, 'native_head_format': args.native_head_format,
             'stages': model.stage_metrics, 'fpga': model.backend.metrics}, indent=2) + '\n')
    finally:
        profiler.dump_stats(str(args.out / 'profile.prof'))
        with (args.out / 'profile.txt').open('w') as stream:
            pstats.Stats(profiler, stream=stream).sort_stats('cumulative').print_stats(60)
        model.close()


if __name__ == '__main__':
    main()
