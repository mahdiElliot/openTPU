"""Compare the physical audio projection kernels bit for bit with the ISA."""
import argparse
import json
from pathlib import Path

import numpy as np

from .audio_matmul import MatrixBackend
from .build_audio import DEFAULT_OUT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', default='192.168.200.2')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT / 'kernel_verification.json')
    parser.add_argument('--kernel', choices=('baseline', 'reuse', 'resident'), default='reuse')
    args = parser.parse_args()
    rng = np.random.default_rng(42)
    board = MatrixBackend(args.address, kernel=args.kernel)
    reference = MatrixBackend(isa=True)
    checks = []
    try:
        for rows, k, n, bits in ((1, 128, 73, 4), (7, 1152, 259, 4), (2, 2048, 513, 8)):
            packed = rng.integers(0, 256, (n, k * bits // 8), dtype=np.uint8)
            scales = rng.uniform(.01, .04, (n, k // 32)).astype(np.float32)
            inputs = rng.standard_normal((rows, k)).astype(np.float32)
            key = (rows, k, n, bits)
            matrices = [b.cache_packed(key, packed, scales, None, bits, 32, k, n)
                        for b in (board, reference)]
            actual = board.multiply(inputs, matrices[0], n)
            expected = reference.multiply(inputs, matrices[1], n)
            different = int(np.count_nonzero(actual.view('<u4') != expected.view('<u4')))
            check = dict(rows=rows, k=k, n=n, bits=bits, different_words=different,
                         passed=different == 0)
            checks.append(check)
            print('AUDIO_MATRIX_CHECK', check, flush=True)
            if different:
                raise RuntimeError('Physical audio projection differs from the ISA')
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(dict(passed=True, checks=checks, metrics=board.metrics), indent=2) + '\n')
    finally:
        board.close()


if __name__ == '__main__':
    main()
