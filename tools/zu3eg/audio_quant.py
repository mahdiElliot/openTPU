"""Compile and call the host's exact native INT4 packer."""
import ctypes as C
import hashlib
from pathlib import Path
import subprocess

import numpy as np

from opentpu import quant as Q

_LIBRARY = None


def library():
    global _LIBRARY
    if _LIBRARY is None:
        source = Path(__file__).with_suffix('.c')
        key = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
        output = source.parents[2] / 'build/zu3eg/audio_quant' / f'quant_{key}.so'
        if not output.exists():
            output.parent.mkdir(parents=True, exist_ok=True)
            temporary = output.with_suffix('.tmp.so')
            subprocess.run(['cc', '-std=c11', '-O3', '-Wall', '-Wextra', '-Werror',
                            '-fPIC', '-shared', '-fopenmp', '-ffp-contract=off', '-march=native',
                            str(source), '-lm', '-o', str(temporary)], check=True)
            temporary.replace(output)
        _LIBRARY = C.CDLL(str(output))
        _LIBRARY.otpu_quantize_int4.argtypes = ([C.c_void_p] * 3 + [C.c_int] * 5
                                               + [C.c_void_p, C.c_int, C.c_int])
        _LIBRARY.otpu_quantize_int4.restype = C.c_int
    return _LIBRARY


def quantize_int4(values, depth=64, threads=4):
    values = np.ascontiguousarray(values, np.float32)
    if values.ndim != 2 or values.shape[1] % depth or not np.isfinite(values).all():
        raise ValueError('Finite matrix with a whole number of depth blocks required')
    maxima = np.max(np.abs(values), axis=1)
    if np.any((maxima > 0) & (maxima < np.finfo(np.float32).tiny * 512)):
        # Preserve NumPy's edge-case behavior when the row scale underflows.
        return Q.quantize_mxu(values, 'int4', depth)
    n, k = values.shape
    data = np.zeros((n, Q.row_bytes(k, 'int4', depth)), np.uint8)
    scales = np.zeros((n, Q.scale_bytes(k, 'int4', depth)), np.uint8)
    search = np.ascontiguousarray(Q.SEARCH, np.float64)
    result = library().otpu_quantize_int4(values.ctypes.data, data.ctypes.data, scales.ctypes.data,
        n, k, depth, data.shape[1], scales.shape[1], search.ctypes.data, len(search), threads)
    if result:
        raise ValueError('Unsupported native INT4 packing shape')
    return data, scales
