"""Packed ONNX Q4/Q8 projections executed by the MYIR openTPU matrix unit.

The source checkpoint's block-scaled weights are converted to openTPU's native
INT4/INT8 format once, then cached in physical board DDR. There is no CPU matrix
fallback. Quantization and partial-sum ordering follow the openTPU ISA.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
import threading

import numpy as np

from opentpu import isa as I, language as ol, quant as Q
from opentpu.compiler import Affine, QTensor, Tensor
from opentpu.isasim import Machine
from opentpu import target as T
from .ethernet import Ethernet
from .jtag import CONTROL_BASE, DDR_BASE, program_words

TARGET = 'mys-zu3eg:d64-m2-r6-cl2-fused'
INPUT = 0
OUTPUT = 1 << 20
PROGRAM = 3 << 20
WEIGHTS = 4 << 20
DDR_LIMIT = 0x70000000
N_TILE = 256


def align(n, step=128):
    return (n + step - 1) // step * step


def tensor(address, rows, cols):
    return Tensor(Affine(address), (rows, cols), (cols, 1))


def check_audio_board(link, cfg):
    identity = link.read(CONTROL_BASE, 8).view('<u4').tolist()
    expected = [0x4f545055, cfg.D << 16 | cfg.MCOLS << 8 | cfg.LANES]
    if identity != expected:
        raise RuntimeError('Program the qualified MYIR accelerator before audio inference')
    khz = int(link.read(CONTROL_BASE + 0x44, 4).view('<u4')[0])
    arch = int(link.read(CONTROL_BASE + 0x9c, 4).view('<u4')[0])
    status = int(link.read(CONTROL_BASE + 0xc, 4).view('<u4')[0])
    if khz != 200000 or arch != T.arch_hash(cfg):
        raise RuntimeError('The programmed clock/architecture differs from the audio target')
    if status & 0x80 or not status & 8:
        raise RuntimeError('Stop the other board application before audio inference')
    return khz


@ol.jit
def projection(x, weight, out, n_tile: int, k_tile: int):
    """Tile both dimensions to bound ACT RAM and scratchpad use."""
    n, k = weight.shape
    for column in ol.range(n // n_tile):
        c = column * n_tile
        result = ol.zeros([x.shape[0], n_tile])
        for part in ol.static_range(k // k_tile):
            p = part * k_tile
            activation = ol.load(x[:, p:p + k_tile])
            ol.dot(activation, weight[c:c + n_tile, p:p + k_tile], acc=result)
        ol.store(out[:, c:c + n_tile], result)


@ol.jit
def projection_reuse(x, weight, out, n_tile: int, k_tile: int):
    """Quantize each K part once and reuse ACT RAM across every output column.

    Partial sums round in exactly the baseline order. DDR holds them between K
    parts, keeping both the scratchpad and activation footprint bounded.
    """
    n, k = weight.shape
    for part in ol.static_range(k // k_tile):
        p = part * k_tile
        operand = ol.quantize(ol.load(x[:, p:p + k_tile]), free=True)
        for column in ol.range(n // n_tile):
            c = column * n_tile
            result = ol.zeros([x.shape[0], n_tile]) if part == 0 else ol.load(out[:, c:c + n_tile])
            ol.dot(operand, weight[c:c + n_tile, p:p + k_tile], acc=result)
            ol.store(out[:, c:c + n_tile], result)


@ol.jit
def projection_resident(x, weight, out, n_tile: int, k_tile: int):
    """Keep independent quantizer scales in ACT and reduce DDR partial writes."""
    n, k = weight.shape
    parts = k // k_tile
    # Two buffers' worth of spare ACT blocks keep the next batch allocatable.
    batch = max(1, min(parts, (ol.act_blocks() - k_tile // ol.block_size()) //
                        (k_tile // ol.block_size())))
    for first in ol.static_range(0, parts, batch):
        operands = [ol.quantize(ol.load(x[:, p * k_tile:(p + 1) * k_tile]), free=True)
                    for p in ol.static_range(first, min(first + batch, parts))]
        for column in ol.range(n // n_tile):
            c = column * n_tile
            result = ol.zeros([x.shape[0], n_tile]) if first == 0 else ol.load(out[:, c:c + n_tile])
            for offset in ol.static_range(len(operands)):
                p = (first + offset) * k_tile
                ol.dot(operands[offset], weight[c:c + n_tile, p:p + k_tile], acc=result)
            ol.store(out[:, c:c + n_tile], result)
        del operands


def unpack_weights(packed, scales, zero, bits, block, k, n, zero_format=0):
    """The source MatMulNBits [N,K] values, including packed zero points."""
    if bits not in (4, 8) or block < 1 or zero_format not in (0, 1, 2):
        raise ValueError('Unsupported packed matrix format')
    groups = (k + block - 1) // block
    blob = (block * bits + 7) // 8
    raw = np.asarray(packed, np.uint8).reshape(n, groups, blob)
    if bits == 4:
        values = np.stack((raw & 15, raw >> 4), axis=-1).reshape(n, groups, -1)
    else:
        values = raw
    if zero_format == 0:
        zeros = np.float32(1 << (bits - 1))
    elif zero_format == 2:
        zeros = np.asarray(zero, np.float32).reshape(n, groups, 1)
    else:
        z = np.asarray(zero, np.uint8).reshape(n, (groups * bits + 7) // 8)
        if bits == 4:
            z = np.stack((z & 15, z >> 4), axis=-1).reshape(n, -1)
        zeros = z[:, :groups, None].astype(np.float32)
    result = (values[:, :, :block].astype(np.float32) - zeros)
    result *= np.asarray(scales, np.float32).reshape(n, groups, 1)
    return result.reshape(n, groups * block)[:, :k]


@dataclass
class Matrix:
    address: int
    scale_address: int
    n: int
    k: int
    fmt: str
    k_tile: int
    data: np.ndarray | None = None
    scales: np.ndarray | None = None


class MatrixBackend:
    """One exclusive Ethernet connection and a bounded resident weight cache."""

    def __init__(self, address='172.16.142.169', *, isa=False, memory_bytes=64 << 20, kernel=None):
        self.cfg = T.config(TARGET)
        self.device_lock = threading.RLock()
        self.device_queue = threading.Condition()
        self.device_waiters = deque()
        self.device_error = None
        self._execution = threading.local()
        self.isa = isa
        self.link = None if isa else Ethernet(address)
        self.memory = np.zeros(memory_bytes, np.uint8) if isa else None
        self.limit = memory_bytes if isa else DDR_LIMIT
        self.kernel = kernel or os.environ.get('OTPU_AUDIO_KERNEL', 'baseline')
        if self.kernel not in ('baseline', 'reuse', 'resident'):
            raise ValueError('Unknown audio matrix kernel')
        self.next = WEIGHTS
        self.input_address, self.output_address, self.program_address = INPUT, OUTPUT, PROGRAM
        self.matrices = {}
        self.programs = {}
        self.exchange = False
        self.metrics = dict(matrix_calls=0, device_runs=0, device_cycles=0,
                            weight_upload_bytes=0, input_upload_bytes=0,
                            weight_cache_hits=0, cpu_matrix_fallbacks=0,
                            combined_executions=0,
                            core_khz=200000)
        if self.link is not None:
            try:
                self.metrics['core_khz'] = check_audio_board(self.link, self.cfg)
                self.exchange = self.kernel != 'baseline' and bool(self.link.capabilities() & 1)
            except Exception:
                self.close()
                raise

    def close(self):
        if self.link is not None:
            self.link.close()
            self.link = None

    def reserve_prefix(self, size):
        if self.matrices:
            raise RuntimeError('Reserve native model storage before caching matrices')
        base = align(size, 4096)
        self.input_address, self.output_address = base + INPUT, base + OUTPUT
        self.program_address, self.next = base + PROGRAM, base + WEIGHTS
        if self.next >= self.limit:
            raise MemoryError('Native model exceeds accelerator DDR')

    def write(self, address, value):
        data = np.ascontiguousarray(value).view(np.uint8).reshape(-1)
        if address < 0 or address + data.size > self.limit:
            raise MemoryError('Audio transfer exceeds the accelerator DDR window')
        if self.isa:
            self.memory[address:address + data.size] = data
        else:
            for at in range(0, data.size, 8 << 20):
                self.link.write(DDR_BASE + address + at, data[at:at + (8 << 20)])

    def cache(self, key, values, fmt):
        if key in self.matrices:
            self.metrics['weight_cache_hits'] += 1
            return self.matrices[key]
        values = np.asarray(values, np.float32)
        n, k = values.shape
        k_tile = min(1024, align(k, 2 * self.cfg.D))
        padded = np.zeros((align(n, N_TILE), align(k, k_tile)), np.float32)
        padded[:n, :k] = values
        if fmt == 'int4' and self.kernel != 'baseline':
            from .audio_quant import quantize_int4
            data, scales = quantize_int4(padded, self.cfg.D)
        else:
            data, scales = Q.quantize_mxu(padded, fmt, self.cfg.D)
        return self.store_matrix(key, data, scales, padded.shape, fmt, k_tile)

    def cache_packed(self, key, packed, scales, zero, bits, block, k, n, zero_format=0):
        if key in self.matrices:
            self.metrics['weight_cache_hits'] += 1
            return self.matrices[key]
        if bits != 4 or block != 32 or zero_format != 0 or np.any(scales < 0):
            values = unpack_weights(packed, scales, zero, bits, block, k, n, zero_format)
            return self.cache(key, values, 'int4' if bits == 4 else 'int8')
        # Preserve every original signed Q4 code. Only its floating block scales
        # are mapped to the MXU's 6-bit sub-block multipliers and block shifts.
        # D=64 has four 16-value sub-blocks: each source scale covers two.
        groups = (k + block - 1) // block
        k_tile = min(1024, align(k, 128))
        shape = (align(n, N_TILE), align(k, k_tile))
        data = np.zeros((shape[0], Q.row_bytes(shape[1], 'int4', self.cfg.D)), np.uint8)
        data[:n, :groups * 16] = np.asarray(packed, np.uint8).reshape(n, groups * 16) ^ 0x88
        sc = np.zeros((shape[0], shape[1] // 32), np.float32)
        sc[:n, :groups] = np.asarray(scales, np.float32).reshape(n, groups)
        sub = np.repeat(sc, 2, axis=1).reshape(shape[0], -1, 4)
        maximum = sub.max(axis=(1, 2))
        sw = np.where(maximum > 0, maximum / np.float32(63), 1).astype(np.float32)
        from opentpu.fp32 import mx_offset
        dw = mx_offset(sub.max(axis=2), maximum[:, None])
        mult = np.clip(np.rint(np.ldexp(sub / sw[:, None, None], dw[:, :, None].astype(np.int32))),
                       0, 63).astype(np.uint32)
        native_scales = Q.pack_scales('int4', sw, dw=dw, m=mult)
        return self.store_matrix(key, data, native_scales, shape, 'int4', k_tile)

    def store_matrix(self, key, data, scales, shape, fmt, k_tile):
        with self.transaction():
            if key in self.matrices:
                self.metrics['weight_cache_hits'] += 1
                return self.matrices[key]
            address, scale_address = self.next, align(self.next + data.nbytes)
            end = align(scale_address + scales.nbytes)
            if end > self.limit:
                raise MemoryError('Resident audio weights exceed the board DDR window')
            matrix = Matrix(address, scale_address, shape[0], shape[1], fmt,
                            k_tile, data if self.isa else None, scales if self.isa else None)
            self.write(address, data)
            self.write(scale_address, scales)
            self.next = end
            self.metrics['weight_upload_bytes'] += data.nbytes + scales.nbytes
            self.matrices[key] = matrix
            return matrix

    def execution_counts(self):
        """Counters for this caller, excluding concurrent work on the board."""
        return {key: getattr(self._execution, key, 0)
                for key in ('matrix_calls', 'device_runs', 'device_cycles')}

    def _count_execution(self, key, amount):
        self.metrics[key] += amount
        setattr(self._execution, key, getattr(self._execution, key, 0) + amount)

    @contextmanager
    def transaction(self):
        if getattr(self._execution, 'owns_board', False):
            yield
            return
        ticket = object()
        with self.device_queue:
            self.device_waiters.append(ticket)
        try:
            with self.device_queue:
                self.device_queue.wait_for(lambda: self.device_waiters[0] is ticket)
            with self.device_lock:
                if self.device_error is not None:
                    raise RuntimeError('Reconnect after the failed FPGA transaction') from self.device_error
                self._execution.owns_board = True
                try:
                    yield
                except (OSError, RuntimeError) as error:
                    self.device_error = error
                    raise
                finally:
                    self._execution.owns_board = False
        finally:
            with self.device_queue:
                self.device_waiters.remove(ticket)
                self.device_queue.notify_all()

    def execute_program(self, program, words, input_address, inputs, output_address, size, *, label):
        # The transport, IMEM and staging buffers have one owner for the
        # entire transaction. Other host work can proceed between requests.
        with self.transaction():
            if self.exchange:
                (cycles, _, status), data = self.link.execute(
                    self.program_address, words, len(program), DDR_BASE + input_address, inputs,
                    DDR_BASE + output_address, size)
                self.metrics['combined_executions'] += 1
            else:
                self.write(input_address, inputs)
                self.write(self.program_address, words)
                cycles, _, status = self.link.run(self.program_address, len(program), [])
            if status & 0x112 or status & 9 != 9:
                raise RuntimeError(f'{label} accelerator status {status:#x}')
            if not self.exchange:
                data = self.link.read(DDR_BASE + output_address, size)
            self.metrics['input_upload_bytes'] += inputs.nbytes
            self._count_execution('device_runs', 1)
            self._count_execution('device_cycles', cycles)
        return data

    def compile(self, matrix, rows):
        key = (self.kernel, matrix.address, rows)
        if key not in self.programs:
            w = QTensor.weight(matrix.address, matrix.scale_address, matrix.n, matrix.k,
                               matrix.fmt, self.cfg.D)
            kernel = {'baseline': projection, 'reuse': projection_reuse,
                      'resident': projection_resident}[self.kernel]
            n_tile = N_TILE
            if self.kernel != 'baseline':
                n_tile = next(v for v in range(min(4096, matrix.n), 255, -256) if matrix.n % v == 0)
            program = kernel.trace(self.cfg, 0, dict(
                x=tensor(self.input_address, rows, matrix.k), weight=w,
                out=tensor(self.output_address, rows, matrix.n), n_tile=n_tile, k_tile=matrix.k_tile)).finish()
            if len(program) * 8 > self.cfg.IMEM_WORDS:
                raise RuntimeError('Audio projection program exceeds IMEM')
            self.programs[key] = program, program_words(self.cfg, program)
        return self.programs[key]

    def multiply(self, inputs, matrix, columns=None):
        inputs = np.asarray(inputs, np.float32)
        if inputs.ndim != 2 or inputs.shape[1] > matrix.k or not np.isfinite(inputs).all():
            raise ValueError('Invalid matrix input')
        if 4 * self.cfg.act_rows * matrix.k > self.output_address - self.input_address:
            raise MemoryError('Matrix input exceeds the reserved DDR scratch area')
        output = np.empty((inputs.shape[0], columns or matrix.n), np.float32)
        act_rows = self.cfg.act_rows
        # Give a projection a bounded turn, and compile the two possible
        # resident programs before waiting for the board.
        burst_rows = 8 * act_rows
        lengths = {min(len(inputs), act_rows), len(inputs) % act_rows} - {0}
        programs = {rows: self.compile(matrix, rows) for rows in lengths}
        for start in range(0, len(inputs), burst_rows):
            with self.transaction():
                for first in range(start, min(start + burst_rows, len(inputs)), act_rows):
                    rows = min(len(inputs) - first, act_rows)
                    padded = np.zeros((rows, matrix.k), np.float32)
                    padded[:, :inputs.shape[1]] = inputs[first:first + rows]
                    program, words = programs[rows]
                    size = 4 * rows * matrix.n
                    if self.isa:
                        self.write(self.input_address, padded)
                        self.metrics['input_upload_bytes'] += padded.nbytes
                        machine = Machine(replace(self.cfg, DRAM_BYTES=self.limit), [program], [self.memory])
                        machine.run(max_steps=1 << 36)
                        self.memory = machine.slices[0].dram
                        data = self.memory[self.output_address:self.output_address + size].copy()
                        self._count_execution('device_runs', 1)
                    else:
                        data = self.execute_program(program, words, self.input_address, padded,
                                                    self.output_address, size, label='Audio matrix')
                    output[first:first + rows] = data.view('<f4').reshape(rows, matrix.n)[:, :output.shape[1]]
        if not np.isfinite(output).all():
            raise RuntimeError('Nonfinite FPGA matrix output')
        with self.device_lock:
            self._count_execution('matrix_calls', 1)
        return output
