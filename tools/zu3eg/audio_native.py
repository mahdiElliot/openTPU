"""Whole LFM2 language decoder on the MYIR FPGA, including its recurrent state."""
from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from dataclasses import replace
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from opentpu import language as ol, qcache as QC, quant as Q
from opentpu.compiler import Tensor, Affine, QTensor, KVDesc, CompileError
from opentpu.kernels.lib import rmsnorm
from opentpu.llm import lfm2 as L
from opentpu.llm.qwen3 import (_inputs, _inputs_rows, _attention, _attention_rows,
                              _mlp, amask_bytes, amask_table, rope_tables)
from opentpu.llm.tiled import Res, _attention_tile, _lfm2_stack
from .audio_matmul import align, tensor
from .audio_quant import quantize_int4
from .build_audio import file_sha256
from .jtag import program_words


ATTENTION_BLOCK = 64
DIRECT_DECODE_CAPACITY = 512


def shifted(value, base):
    """Relocate a model's typed descriptors without changing loop expressions."""
    if isinstance(value, Tensor):
        return replace(value, base=Affine.of(value.base) + base)
    if isinstance(value, QTensor):
        return replace(value, data=Affine.of(value.data) + base,
                       scale=None if value.scale is None else Affine.of(value.scale) + base,
                       parts=None if value.parts is None else tuple(shifted(p, base) for p in value.parts))
    if isinstance(value, KVDesc):
        result = copy.copy(value)
        result.heads = {h: {k: Affine.of(a) + base for k, a in fields.items()}
                        for h, fields in value.heads.items()}
        return result
    if isinstance(value, SimpleNamespace):
        result = SimpleNamespace(**{k: shifted(v, base) for k, v in vars(value).items() if k != 'layer'})
        if hasattr(value, 'layer'):
            result.layer = lambda index, iteration=None: shifted(value.layer(index, iteration), base)
        return result
    if isinstance(value, list):
        return [shifted(v, base) for v in value]
    return value


@ol.jit
def language_step(m, hidden, logits, position: int, rows: int, head: bool, prefill_mask=None):
    spec = m.spec
    compact = ((rows > 1 or position >= DIRECT_DECODE_CAPACITY)
               and prefill_mask is not None and m.stack is not None
               and position % ATTENTION_BLOCK + rows <= ATTENTION_BLOCK)
    if rows == 1 and not compact:
        x, cosine, sine = _inputs(m, position)
    else:
        positions = [(0, position + r) for r in range(rows)]
        x, cosine, sine = _inputs_rows(m, positions)
    if compact:
        residual = Res(x)

    def mixer(lw):
        if lw.kind == L.CONV:
            x.set(L._conv(x, lw, position, spec) if rows == 1 else
                  L._conv_rows(x, lw, position, spec))
        elif compact:
            _attention_tile(residual, lw, cosine, sine, position, rows, spec, ATTENTION_BLOCK,
                            parts=1, oscr=m.oscr, loop=2, amask=prefill_mask)
        elif rows == 1:
            x.set(_attention(x, lw, cosine, sine, position, spec, ATTENTION_BLOCK))
        else:
            x.set(_attention_rows(x, lw, cosine, sine, positions, spec, ATTENTION_BLOCK))

    def mlp(lw):
        x.set(_mlp(x, lw, spec))

    def layer(index, iteration):
        lw = m.layer(index, iteration)
        mixer(lw)
        mlp(lw)

    if compact:
        _lfm2_stack(m, mixer, mlp)
    else:
        L.run_layers(m.plan, layer)
    normalized = rmsnorm(x[rows - 1:rows, :], ol.load(m.g_final), spec.eps)
    ol.store(hidden, normalized)
    if head:
        operand = ol.quantize(normalized)
        for first in ol.static_range(0, spec.vocab, 8192):
            last = min(first + 8192, spec.vocab)
            ol.store(logits[:, first:last], ol.dot(operand, m.head[first:last, :]))


@ol.jit
def language_head(m, hidden, logits):
    operand = ol.quantize(ol.load(hidden))
    for first in ol.static_range(0, m.spec.vocab, 8192):
        last = min(first + 8192, m.spec.vocab)
        ol.store(logits[:, first:last], ol.dot(operand, m.head[first:last, :]))


class LanguageWeights(Mapping):
    def __init__(self, directory):
        from safetensors import safe_open
        self.file = safe_open(str(Path(directory) / 'model.safetensors'), 'pt')
        self.names = {'model.' + k[4:]: k for k in self.file.keys() if k.startswith('lfm.')}
        self.small = {}

    def __iter__(self):
        return iter(self.names)

    def __len__(self):
        return len(self.names)

    def __contains__(self, name):
        return name in self.names

    def __getitem__(self, name):
        if name in self.small:
            return self.small[name]
        import torch
        value = self.file.get_tensor(self.names[name]).to(torch.float32).numpy()
        if value.nbytes <= 1 << 20:
            self.small[name] = value
        return value


class FastBatch:
    def submit(self, weights, fmt, depth, done):
        done(*(quantize_int4(weights, depth) if fmt == 'int4' else Q.quantize_mxu(weights, fmt, depth)))

    def wait(self):
        pass


def language_cache_directory(directory, rows, head_format):
    name = 'native_lfm2' if rows == 2 else f'native_lfm2_r{rows}'
    if head_format != 'int8':
        name += f'_{head_format}'
    return Path(directory) / name


def language_capacity(cfg, requested):
    # Smaller C profiles can reuse the original image. The caller enforces
    # their logical limit, while the FPGA stores whole KV blocks.
    return max(DIRECT_DECODE_CAPACITY, align(requested, cfg.D))


class NativeLanguage:
    def __init__(self, owner, checkpoint, directory, rows=2, head_format='int8',
                 capacity=DIRECT_DECODE_CAPACITY):
        self.owner, self.backend = owner, owner.backend
        if head_format not in ('int8', 'int4'):
            raise ValueError('Native language head format must be int8 or int4')
        self.directory = language_cache_directory(directory, rows, head_format)
        self.directory.mkdir(parents=True, exist_ok=True)
        checkpoint = Path(checkpoint)
        config = json.loads((checkpoint / 'config.json').read_text())['lfm']
        (self.directory / 'config.json').write_text(json.dumps(config))
        self.spec = L.Spec.from_hf(self.directory)
        capacity = language_capacity(self.backend.cfg, capacity)
        self.image = self.spec.image(self.backend.cfg, capacity, rows=rows,
                                    wformat='int4', head_format=head_format)
        self.hidden_address = align(self.image.nbytes)
        self.logits_address = self.hidden_address + 4 * self.spec.hidden
        self.end = self.logits_address + 4 * self.spec.vocab
        self.prefill_mask = None
        if rows > 1 or capacity > DIRECT_DECODE_CAPACITY:
            cols = self.backend.cfg.MCOLS
            masks = amask_table(ATTENTION_BLOCK, cols)
            table = np.zeros(amask_bytes(ATTENTION_BLOCK, cols) // 4, '<f4')
            table[:masks.size] = masks.reshape(-1)
            address = align(self.end)
            self.prefill_mask = address, masks.strides[0]
            self.end = address + table.nbytes
        self.backend.reserve_prefix(self.end)
        source = checkpoint / 'model.safetensors'
        identity = dict(config=config, arch=asdict(self.backend.cfg), version=1, rows=rows,
                        checkpoint=(source.stat().st_size, source.stat().st_mtime_ns),
                        layout=hashlib.sha256(Path(L.__file__).read_bytes()).hexdigest(),
                        quantizer=hashlib.sha256(Path(__file__).with_name('audio_quant.c').read_bytes()).hexdigest())
        if head_format != 'int8':
            identity['head_format'] = head_format
        if capacity != DIRECT_DECODE_CAPACITY:
            identity['capacity'] = capacity
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        binary, manifest = self.directory / 'image.bin', self.directory / 'image.json'
        metadata = json.loads(manifest.read_text()) if manifest.exists() else {}
        if (binary.exists() and metadata.get('key') == key and
                binary.stat().st_size == self.image.nbytes and metadata.get('sha256') == file_sha256(binary)):
            images = [np.fromfile(binary, np.uint8)]
            print('NATIVE_LFM_IMAGE_CACHE_HIT', flush=True)
        else:
            print('BUILDING_NATIVE_LFM_IMAGE', self.image.nbytes, 'bytes', flush=True)
            with patch.object(QC, 'Batch', FastBatch):
                images = self.image.build(LanguageWeights(checkpoint))
            temporary = binary.with_suffix('.tmp')
            images[0].tofile(temporary)
            temporary.replace(binary)
            manifest.write_text(json.dumps(dict(key=key, sha256=file_sha256(binary),
                                                image_bytes=self.image.nbytes), indent=2) + '\n')
        print('LOADING_NATIVE_LFM_IMAGE', flush=True)
        self.backend.write(0, images[0])
        self.backend.metrics['weight_upload_bytes'] += images[0].nbytes
        if self.prefill_mask is not None:
            self.backend.write(self.prefill_mask[0], table)
        self.position = 0
        self.programs = {}
        self.body_programs = {}
        self.pool = ThreadPoolExecutor(1, thread_name_prefix='audio-lfm-compile')
        self.pending = None
        self.pending_key = None
        self.prefill_capacity = {}
        self.unsupported = {}
        self.next_rows = 1
        self.head_program = language_head.trace(self.backend.cfg, 0, dict(m=self.image.descriptors(0),
             hidden=tensor(self.hidden_address, 1, self.spec.hidden),
             logits=tensor(self.logits_address, 1, self.spec.vocab))).finish()
        self.head_words = program_words(self.backend.cfg, self.head_program)
        self.rope = [rope_tables(self.spec, p) for p in range(self.image.cap)]
        self.outputs = [SimpleNamespace(name='logits'), SimpleNamespace(name='hidden_states')]
        self.backend.metrics['native_decoder_runs'] = 0
        self.backend.metrics['native_decoder_tokens'] = 0

    def get_inputs(self):
        return []

    def get_outputs(self):
        return self.outputs

    def reset(self):
        self.finish_pending()
        self.position = 0
        for address, size in self.image.state_regions():
            self.backend.write(address, np.zeros(size, np.uint8))

    def close(self):
        self.pool.shutdown(wait=True)

    def finish_pending(self):
        if self.pending is not None:
            try:
                self.pending.result()
            except CompileError:
                # A speculative large prefill program may exceed IMEM/TMEM.
                # Its smaller replacement is selected before any execution.
                pass
            finally:
                self.pending = None
                self.pending_key = None

    def recommended_rows(self, position, maximum):
        return min(maximum, self.image.rows, ATTENTION_BLOCK - position % ATTENTION_BLOCK,
                   self.prefill_capacity.get(position // ATTENTION_BLOCK, self.image.rows))

    def fit_rows(self, position, maximum):
        self.finish_pending()
        limit = self.recommended_rows(position, maximum)
        for rows in range(limit, 0, -1):
            try:
                self.compile_body(position, rows)
                bucket = position // ATTENTION_BLOCK
                if rows < limit:
                    self.prefill_capacity[bucket] = min(self.prefill_capacity.get(bucket, self.image.rows), rows)
                elif limit == self.image.rows:
                    self.prefill_capacity[bucket] = rows
                return rows
            except CompileError:
                continue
        raise CompileError(f'No native prefill program fits at position {position}')

    def compile_body(self, position, rows):
        key = position, rows
        if key in self.unsupported:
            raise CompileError(self.unsupported[key])
        if key not in self.body_programs:
            try:
                program = language_step.trace(self.backend.cfg, 0, dict(m=self.image.descriptors(0),
                    hidden=tensor(self.hidden_address, 1, self.spec.hidden),
                    logits=tensor(self.logits_address, 1, self.spec.vocab),
                    position=position, rows=rows, head=False,
                    prefill_mask=self.prefill_mask), fit='best' if rows > 2 else 'next').finish()
                if (len(program) - 1 + len(self.head_program)) * 8 > self.backend.cfg.IMEM_WORDS:
                    raise CompileError('Native prefill program exceeds IMEM')
            except CompileError as error:
                self.unsupported[key] = str(error)
                raise
            self.body_programs[key] = program, program_words(self.backend.cfg, program)
        return self.body_programs[key]

    def compile(self, position, rows, head):
        key = position, rows, head
        if key not in self.programs:
            self.finish_pending()
            program, words = self.compile_body(position, rows)
            if head:
                program = program[:-1] + self.head_program
                words = np.concatenate((words[:-8], self.head_words))
            if len(program) * 8 > self.backend.cfg.IMEM_WORDS:
                raise RuntimeError('Native language program exceeds IMEM')
            self.programs[key] = program, words
        return self.programs[key]

    def run(self, output_names, feed):
        values = np.asarray(feed['inputs_embeds'], np.float32)[0]
        rows = len(values)
        if not 1 <= rows <= self.image.rows or self.position + rows > self.image.cap:
            raise ValueError('Invalid native language row count/position')
        if feed['attention_mask'].shape[1] != self.position + rows:
            raise ValueError('Native language position and attention mask differ')
        head = self.owner.decoder_logits
        program, words = self.compile(self.position, rows, head)
        io, d, h = self.image.io, self.spec.head_dim, self.spec.hidden
        last = io['sin'] + 2 * d * self.image.rows
        inputs = np.zeros(last // 4, '<f4')
        inputs[io['x'] // 4:io['x'] // 4 + rows * h] = values.reshape(-1)
        for row in range(rows):
            cosine, sine = self.rope[self.position + row]
            at = io['cos'] // 4 + row * (d // 2)
            inputs[at:at + d // 2] = cosine
            at = io['sin'] // 4 + row * (d // 2)
            inputs[at:at + d // 2] = sine
        count = 4 * (h + (self.spec.vocab if head else 0))
        backend = self.backend
        following = self.position + rows
        if following + self.next_rows <= self.image.cap:
            self.finish_pending()
            next_rows = self.recommended_rows(following, self.next_rows)
            self.pending_key = (following, next_rows)
            self.pending = self.pool.submit(self.compile_body, following, next_rows)
        output = backend.execute_program(program, words, 0, inputs, self.hidden_address,
                                         count, label='Native language')
        backend.metrics['native_decoder_runs'] += 1
        backend.metrics['native_decoder_tokens'] += rows
        self.position += rows
        words_out = output.view('<f4')
        hidden = words_out[:h].reshape(1, 1, h).copy()
        logits = words_out[h:].reshape(1, 1, -1).copy() if head else np.zeros((1, 1, self.spec.vocab), np.float32)
        result = dict(logits=logits, hidden_states=hidden)
        return [result[name] for name in (output_names or ('logits', 'hidden_states'))]


class DepthWeights(LanguageWeights):
    def __init__(self, directory):
        super().__init__(directory)
        self.qkv = {}
        self.permutation = np.arange(32).reshape(16, 2).T.reshape(-1)

    def read(self, name):
        import torch
        return self.file.get_tensor(name).to(torch.float32).numpy()

    def __getitem__(self, name):
        if name == 'model.embedding_norm.weight':
            return self.read('depth_embeddings.0.embedding_norm.weight')
        if name == 'lm_head.weight':
            return self.read('depth_embeddings.0.to_logits.weight')
        parts = name.split('.')
        index, suffix = int(parts[2]), '.'.join(parts[3:])
        prefix = f'depthformer.layers.{index}.'
        if suffix.startswith('self_attn.'):
            field = suffix[len('self_attn.'):]
            if field in ('q_proj.weight', 'k_proj.weight', 'v_proj.weight'):
                if index not in self.qkv:
                    self.qkv[index] = self.read(prefix + 'operator.qkv_proj.weight')
                qkv = self.qkv[index]
                if field == 'q_proj.weight':
                    return qkv[:1024].reshape(32, 32, 1024)[:, self.permutation].reshape(1024, 1024)
                if field == 'k_proj.weight':
                    return qkv[1024:1280].reshape(8, 32, 1024)[:, self.permutation].reshape(256, 1024)
                return qkv[1280:]
            if field in ('q_layernorm.weight', 'k_layernorm.weight'):
                return self.read(prefix + 'operator.bounded_attention.' + field)[self.permutation]
            return self.read(prefix + 'operator.' + field)
        return self.read(prefix + suffix)


class NativeDepth:
    """Six transformer layers and selected logits head in one FPGA launch."""
    def __init__(self, owner, checkpoint, base):
        self.owner, self.backend = owner, owner.backend
        self.base = align(base, 4096)
        self.spec = L.Spec(hidden=1024, kinds=(L.ATTN,) * 6, n_q=32, n_kv=8,
                           head_dim=32, ffn=2816, vocab=2049, tied=False)
        self.image = self.spec.image(self.backend.cfg, 64, rows=1,
                                    wformat='int4', head_format='int8')
        weights = DepthWeights(checkpoint)
        print('BUILDING_NATIVE_DEPTH_IMAGE', self.image.nbytes, 'bytes', flush=True)
        with patch.object(QC, 'Batch', FastBatch):
            data = self.image.build(weights)[0]
        self.heads = [QTensor.weight(self.base + self.image.head[0], self.base + self.image.head[1],
                                    2049, 1024, 'int8', self.backend.cfg.D)]
        at = align(self.base + self.image.nbytes)
        extras = []
        for index in range(1, 8):
            q, scales = Q.quantize_mxu(weights.read(f'depth_embeddings.{index}.to_logits.weight'),
                                       'int8', self.backend.cfg.D)
            address, scale_address = at, align(at + q.nbytes)
            at = align(scale_address + scales.nbytes)
            self.heads.append(QTensor.weight(address, scale_address, 2049, 1024,
                                            'int8', self.backend.cfg.D))
            extras.extend(((address, q), (scale_address, scales)))
        self.hidden_address = at
        self.logits_address = at + 4096
        self.end = self.logits_address + 4 * 2049
        self.backend.reserve_prefix(self.end)
        self.backend.write(self.base, data)
        self.backend.metrics['weight_upload_bytes'] += data.nbytes
        for address, value in extras:
            self.backend.write(address, value)
            self.backend.metrics['weight_upload_bytes'] += value.nbytes
        self.norms = [weights.read(f'depth_embeddings.{i}.embedding_norm.weight') for i in range(8)]
        self.embeddings = [weights.read(f'depth_embeddings.{i}.embedding.weight') for i in range(8)]
        self.linear = self.backend.cache(('native_depth_linear',), weights.read('depth_linear.weight'), 'int4')
        self.bias = weights.read('depth_linear.bias')
        self.rope = [rope_tables(self.spec, i) for i in range(8)]
        self.programs = []
        self.capture = False
        self.captured = {}
        for index in range(8):
            m = shifted(self.image.descriptors(0), self.base)
            m.head = self.heads[index]
            program = language_step.trace(self.backend.cfg, 0, dict(m=m,
                hidden=tensor(self.hidden_address, 1, 1024), logits=tensor(self.logits_address, 1, 2049),
                position=index, rows=1, head=True)).finish()
            if len(program) * 8 > self.backend.cfg.IMEM_WORDS:
                raise RuntimeError('Native depthformer exceeds IMEM')
            self.programs.append((program, program_words(self.backend.cfg, program)))
        self.backend.metrics['native_depth_runs'] = 0

    def frame(self, hidden, rng, temperature, top_k):
        import time
        backend = self.backend
        before, begin = backend.execution_counts(), time.perf_counter()
        slices = (backend.multiply(np.asarray(hidden, np.float32).reshape(1, 2048), self.linear, 8192)[0]
                  + self.bias).reshape(8, 1024)
        codes = []
        self.captured = {}
        for index in range(8):
            x = slices[index] if index == 0 else slices[index] + self.embeddings[index - 1][codes[-1]]
            io = self.image.io
            payload = np.zeros((io['gf'] + 4096) // 4, '<f4')
            payload[io['x'] // 4:io['x'] // 4 + 1024] = x
            payload[io['cos'] // 4:io['cos'] // 4 + 16] = self.rope[index][0]
            payload[io['sin'] // 4:io['sin'] // 4 + 16] = self.rope[index][1]
            payload[io['gf'] // 4:io['gf'] // 4 + 1024] = self.norms[index]
            program, words = self.programs[index]
            count = 4 * (1024 + 2049)
            output = backend.execute_program(program, words, self.base, payload, self.hidden_address,
                                             count, label='Native depthformer')
            backend.metrics['native_depth_runs'] += 1
            logits = output.view('<f4')[1024:].astype(np.float64)
            if not np.isfinite(logits).all():
                raise RuntimeError('Nonfinite native depthformer logits')
            if self.capture:
                self.captured[f'depth_input_{index}'] = payload.copy()
                self.captured[f'depth_logits_{index}'] = logits.astype(np.float32)
            if temperature <= 0 or top_k == 1:
                token = int(logits.argmax())
            else:
                choices = np.argpartition(logits, -top_k)[-top_k:]
                scores = logits[choices] / temperature
                probabilities = np.exp(scores - scores.max())
                token = int(rng.choice(choices, p=probabilities / probabilities.sum()))
            codes.append(token)
        stats = self.owner.stage_metrics.setdefault('depthformer', dict(calls=0, wall_seconds=0,
                                   matrix_calls=0, device_runs=0, device_cycles=0))
        stats['calls'] += 8
        stats['wall_seconds'] += time.perf_counter() - begin
        for key, after in backend.execution_counts().items():
            stats[key] += after - before[key]
        return np.array(codes, np.int64)
