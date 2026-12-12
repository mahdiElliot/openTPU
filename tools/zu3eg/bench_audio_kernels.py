"""Compare projection schedules on the FPGA with identical resident weights."""
import argparse
import json
from pathlib import Path
import statistics
import time

import numpy as np

from .audio_matmul import MatrixBackend
from .build_audio import DEFAULT_OUT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT / 'optimization/kernel_sweep.json')
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    backend = MatrixBackend(kernel='resident')
    rng = np.random.default_rng(42)
    results = []
    try:
        for rows, k, n, bits in ((1, 2048, 16384, 4), (1, 8192, 2048, 4),
                                (1, 2048, 65536, 8), (1, 1024, 2816, 4),
                                (1, 1024, 2049, 8), (6, 512, 2048, 4)):
            packed = rng.integers(0, 256, (n, k * bits // 8), dtype=np.uint8)
            scales = rng.uniform(.01, .04, (n, k // 32)).astype(np.float32)
            matrix = backend.cache_packed((rows, k, n), packed, scales, None, bits, 32, k, n)
            inputs = rng.standard_normal((rows, k)).astype(np.float32)
            expected = None
            entry = dict(rows=rows, k=k, n=n, bits=bits, kernels={})
            for kernel in ('baseline', 'reuse', 'resident'):
                backend.kernel = kernel
                timings, cycles = [], []
                for repeat in range(args.repeats):
                    before = backend.metrics['device_cycles']
                    begin = time.perf_counter()
                    output = backend.multiply(inputs, matrix, n)
                    timings.append(time.perf_counter() - begin)
                    cycles.append(backend.metrics['device_cycles'] - before)
                    if expected is None:
                        expected = output
                    if not np.array_equal(output.view('<u4'), expected.view('<u4')):
                        raise RuntimeError(f'{kernel} changed output bits at {rows},{k},{n}')
                entry['kernels'][kernel] = dict(wall_median=statistics.median(timings),
                    cycles_median=statistics.median(cycles), bit_exact=True)
            results.append(entry)
            print(json.dumps(entry), flush=True)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(results, indent=2) + '\n')
    finally:
        backend.close()


if __name__ == '__main__':
    main()
