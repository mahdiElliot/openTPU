"""The typed six-stage C speech model, with physical openTPU projections."""
from __future__ import annotations

import ctypes as C
import hashlib
import importlib.util
import os
import threading
import time
from pathlib import Path

import numpy as np

from .audio_matmul import MatrixBackend
from .audio_synthesis import STFT_PER_CODE
from .build_audio import DEFAULT_SOURCE, DEFAULT_OUT

PTR = C.c_void_p
NBITS_CALLBACK = C.CFUNCTYPE(C.c_int, *([PTR] * 6 + [C.c_int] * 6))
FLOAT_CALLBACK = C.CFUNCTYPE(C.c_int, *([PTR] * 3 + [C.c_int] * 3))


def array(pointer, shape, dtype=np.float32):
    dtype = np.dtype(dtype)
    count = int(np.prod(shape))
    ctype = np.ctypeslib.as_ctypes_type(dtype)
    return np.ctypeslib.as_array(C.cast(pointer, C.POINTER(ctype)), shape=(count,)).reshape(shape)


class AudioModel:
    def __init__(self, directory=DEFAULT_OUT, source=DEFAULT_SOURCE, *, address='192.168.200.2',
                 cpu_reference=False, isa=False, optimized=True, native_decoder=True, native_depth=True,
                 native_rows=4, native_head_format='int8'):
        source, directory = Path(source), Path(directory)
        self.directory = directory
        spec = importlib.util.spec_from_file_location('lfm25_c_adapter',
                     source / 'projects/lfm25_audio/c_runtime.py')
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        self.model = adapter.CAudioModel(directory / ('model_cpu.so' if cpu_reference else 'model_opentpu.so'),
                        directory / 'model.bin', directory / 'export_manifest.json')
        self.backend = None if cpu_reference else MatrixBackend(address, isa=isa,
                         kernel=os.environ.get('OTPU_AUDIO_KERNEL', 'resident') if optimized else 'baseline')
        self.optimized = optimized
        self.decoder_logits = True
        self.depth_index = None
        self.detokenizer_rows = None
        self.detokenizer_prefix = None
        self._components = {}
        self.native_decoder = None
        self.native_depth = None
        self.error = None
        self.stage = None
        self.stage_metrics = {}
        self.last_cache_stage = None
        self.last_cache_bytes = 0
        self.cpu_reference = cpu_reference
        if self.backend is not None:
            try:
                self.attach_runtime(source, directory, native_decoder, native_depth,
                                    native_rows, native_head_format)
            except Exception:
                self.close()
                raise

    def attach_runtime(self, source, directory, native_decoder, native_depth, native_rows,
                       native_head_format):
        self.nbits_callback = NBITS_CALLBACK(self.nbits)
        self.float_callback = FLOAT_CALLBACK(self.floating)
        lib = self.model.lib
        lib.otpu_set_matrix_callback.argtypes = [NBITS_CALLBACK]
        lib.otpu_set_matrix_callback(self.nbits_callback)
        lib.otpu_set_float_callback.argtypes = [FLOAT_CALLBACK]
        lib.otpu_set_float_callback(self.float_callback)
        if hasattr(lib, 'otpu_set_detokenizer_rows'):
            lib.otpu_set_detokenizer_rows.argtypes = [C.c_int]
        if native_decoder:
            from .audio_native import NativeLanguage
            self.native_decoder = NativeLanguage(self,
                source / 'build/lfm25_audio_1_5b_q4/weights', directory, rows=native_rows,
                head_format=native_head_format, capacity=self.model.interface['profile']['cache_capacity'])
        if native_depth:
            from .audio_native import NativeDepth
            self.native_depth = NativeDepth(self, source / 'build/lfm25_audio_1_5b_q4/weights',
                                           self.native_decoder.end if self.native_decoder is not None else 0)

    def close(self):
        if self.native_decoder is not None:
            self.native_decoder.close()
        if self.backend is not None:
            self.backend.close()
        self.model.close()

    def component(self, name):
        if name not in self._components:
            self._components[name] = Stage(self, name)
        return self._components[name]

    def detokenize(self, codes, prefix=None):
        if not self.optimized:
            prefix = None
        if prefix is not None:
            prefix.begin(codes)
        self.detokenizer_prefix = prefix
        try:
            return self.component('detokenizer').run(['stft_features'], {'audio_codes': codes})[0][0]
        finally:
            self.detokenizer_prefix = None

    def incremental_detokenizer(self):
        library = self.directory / 'model_streaming.so'
        if self.backend is not None and self.optimized and library.is_file():
            return IncrementalDetokenizer(self, library)
        return None

    def packed_matrix(self, weights, scales, zero, k, n, bits, block, zero_format, stage):
        key = ('packed', weights, scales, k, n, bits, block, zero_format)
        if key in self.backend.matrices:
            self.backend.metrics['weight_cache_hits'] += 1
            return key, self.backend.matrices[key]
        groups = (k + block - 1) // block
        packed = array(weights, (n, groups, (block * bits + 7) // 8), np.uint8)
        sw = array(scales, (n, groups))
        z = None
        if zero_format:
            z = array(zero, (n, groups) if zero_format == 2 else
                      (n, (groups * bits + 7) // 8),
                      np.float32 if zero_format == 2 else np.uint8)
        matrix = self.backend.cache_packed(key, packed, sw, z, bits, block, k, n, zero_format)
        if (stage != self.last_cache_stage or
                self.backend.next - self.last_cache_bytes >= 64 << 20):
            print(f'FPGA weight cache: {stage}, {self.backend.next / 2**20:.1f} MiB loaded', flush=True)
            self.last_cache_stage, self.last_cache_bytes = stage, self.backend.next
        return key, matrix

    def nbits(self, output, inputs, weights, scales, zero, bias, rows, k, n, bits, block, zero_format):
        try:
            if self.error is not None:
                return 1
            if self.optimized and self.stage == 'decoder' and not self.decoder_logits and (k, n) == (2048, 65536):
                array(output, (rows, n)).fill(0)
                self.backend.metrics['skipped_decoder_heads'] = self.backend.metrics.get('skipped_decoder_heads', 0) + 1
                return 0
            if (self.optimized and self.stage == 'depthformer' and self.depth_index is not None
                    and self.depth_index > 0 and (k, n) == (2048, 8192)):
                # ONNX specialization lowered If(step_idx == 0) into Where,
                # evaluating this unused branch seven extra times per frame.
                # The selected branch is the supplied depth_slices_in.
                array(output, (rows, n)).fill(0)
                self.backend.metrics['skipped_depth_projections'] = self.backend.metrics.get('skipped_depth_projections', 0) + 1
                return 0
            key, matrix = self.packed_matrix(weights, scales, zero, k, n, bits, block, zero_format, self.stage)
            valid_rows = rows
            speech_projection = (
                self.stage == 'detokenizer' and self.detokenizer_rows is not None
                and rows == self.model.interface['profile']['codec_frames'] * STFT_PER_CODE
            )
            if self.optimized and speech_projection:
                valid_rows = min(rows, self.detokenizer_rows)
            destination = array(output, (rows, n))
            inputs = array(inputs, (rows, k))[:valid_rows]
            bias_values = array(bias, (n,)) if bias else None
            if speech_projection and self.detokenizer_prefix is not None:
                self.detokenizer_prefix.project(key, destination, inputs,
                    lambda values: self.backend.multiply(values, matrix, n), bias_values)
            else:
                result = self.backend.multiply(inputs, matrix, n)
                if bias_values is not None:
                    result += bias_values
                destination[:valid_rows] = result
            if valid_rows < rows:
                destination[valid_rows:].fill(0)
            return 0
        except Exception as error:
            self.error = error
            return 1

    def floating(self, output, inputs, weights, rows, k, n):
        try:
            if self.error is not None:
                return 1
            # The C graph selects one of eight tied depthformer heads into the
            # same temporary buffer. Key its contents, never its reused pointer.
            w = None
            if self.optimized and self.stage == 'depthformer' and self.depth_index is not None:
                # Read-only parameter tables are selected solely by codebook.
                key = ('codebook', self.depth_index, k, n)
            else:
                w = array(weights, (k, n))
                key = ('float', k, n, hashlib.blake2b(w.tobytes(), digest_size=16).digest())
            if key in self.backend.matrices:
                matrix = self.backend.matrices[key]
                self.backend.metrics['weight_cache_hits'] += 1
            else:
                if w is None:
                    w = array(weights, (k, n))
                matrix = self.backend.cache(key, w.T, 'int8')
            array(output, (rows, n))[:] = self.backend.multiply(array(inputs, (rows, k)), matrix, n)
            return 0
        except Exception as error:
            self.error = error
            return 1


class IncrementalDetokenizer:
    """Independent C state for one reply; shares the owner's serialized FPGA."""
    def __init__(self, owner, library):
        self.owner = owner
        self.lib = lib = C.CDLL(str(library))
        lib.otpu_audio_stream_create.restype = PTR
        lib.otpu_audio_stream_destroy.argtypes = [PTR]
        lib.otpu_audio_stream_destroy.restype = None
        lib.otpu_audio_stream_decode.argtypes = [PTR, PTR, PTR, C.c_int, PTR, NBITS_CALLBACK]
        lib.otpu_audio_stream_decode.restype = C.c_int
        self.callback = NBITS_CALLBACK(self.nbits)
        self.error = None
        self.stop_requested = threading.Event()
        self.state = lib.otpu_audio_stream_create()
        if not self.state:
            raise MemoryError('Cannot allocate incremental speech state')

    def nbits(self, output, inputs, weights, scales, zero, bias, rows, k, n, bits, block, zero_format):
        try:
            if self.stop_requested.is_set():
                return 1
            _, matrix = self.owner.packed_matrix(weights, scales, zero, k, n, bits, block,
                                                 zero_format, 'detokenizer')
            result = self.owner.backend.multiply(array(inputs, (rows, k)), matrix, n)
            if bias:
                result += array(bias, (n,))
            array(output, (rows, n))[:] = result
            return 0
        except Exception as error:
            self.error = error
            return 1

    def decode(self, frames):
        codes = np.ascontiguousarray(frames, dtype=np.int64).reshape(-1, 8)
        values = np.empty((len(codes) * STFT_PER_CODE, 1282), np.float32)
        before = self.owner.backend.execution_counts()
        started = time.monotonic()
        # Keep the small projection requests for this bounded chunk together.
        # The worker releases the board before waveform reconstruction and
        # phrase detection, so generation can proceed during those steps.
        with self.owner.backend.transaction():
            rc = self.lib.otpu_audio_stream_decode(self.state, self.owner.model.weights.ctypes.data,
                codes.ctypes.data, len(codes), values.ctypes.data, self.callback)
        if rc or not np.isfinite(values).all():
            raise RuntimeError('Incremental FPGA speech synthesis failed') from self.error
        metrics = self.owner.stage_metrics.setdefault('detokenizer', dict(calls=0, wall_seconds=0,
            matrix_calls=0, device_runs=0, device_cycles=0))
        metrics['calls'] += 1
        metrics['wall_seconds'] += time.monotonic() - started
        for key, after in self.owner.backend.execution_counts().items():
            metrics[key] += after - before[key]
        return values

    def close(self):
        if self.state:
            self.lib.otpu_audio_stream_destroy(self.state)
            self.state = None


class Stage:
    def __init__(self, owner, name):
        self.owner, self.name = owner, name
        self.session = owner.native_decoder if name == 'decoder' and owner.native_decoder is not None else owner.model.component(name)

    def get_inputs(self):
        return self.session.get_inputs()

    def get_outputs(self):
        return self.session.get_outputs()

    def run(self, output_names, feed):
        owner = self.owner
        owner.stage = self.name
        owner.depth_index = int(np.asarray(feed['step_idx'])) if self.name == 'depthformer' else None
        if self.name == 'detokenizer':
            owner.detokenizer_rows = int(feed['audio_codes'].shape[2]) * STFT_PER_CODE if owner.optimized else None
            if hasattr(owner.model.lib, 'otpu_set_detokenizer_rows'):
                owner.model.lib.otpu_set_detokenizer_rows(owner.detokenizer_rows or 0)
        before = owner.backend.execution_counts() if owner.backend else {}
        begin = time.monotonic()
        values = self.session.run(output_names, feed)
        if owner.error is not None:
            raise RuntimeError(f'FPGA execution failed in {self.name}') from owner.error
        if not all(np.isfinite(v).all() for v in values):
            raise RuntimeError(f'Nonfinite output from {self.name}')
        stats = owner.stage_metrics.setdefault(self.name, dict(calls=0, wall_seconds=0,
            matrix_calls=0, device_runs=0, device_cycles=0))
        stats['calls'] += 1
        stats['wall_seconds'] += time.monotonic() - begin
        if owner.backend:
            for key, after in owner.backend.execution_counts().items():
                stats[key] += after - before[key]
        return values
