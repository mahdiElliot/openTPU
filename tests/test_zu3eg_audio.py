"""Audio projections retain Q4 codes and use the same tiled ISA on the board."""
import numpy as np
import pytest

from opentpu import quant as Q
from tools.zu3eg import audio_synthesis
from tools.zu3eg.audio_matmul import MatrixBackend, unpack_weights
from tools.zu3eg.audio_synthesis import (DetokenizerPrefix, SpeechStream, WaveformHistory,
    phrase_boundary, reconstruct, trim_phrase_padding)


def test_packed_q4_zero_points_and_partial_last_block():
    packed = np.array([[[0x10, 0x32], [0x54, 0x76]]], np.uint8)
    scales = np.array([[2, 3]], np.float32)
    result = unpack_weights(packed, scales, np.array([[0x21]], np.uint8), 4, 4, 7, 1, 1)
    np.testing.assert_array_equal(result, [[-2, 0, 2, 4, 6, 9, 12]])


@pytest.mark.parametrize('rows,k,n', [(1, 64, 17), (7, 160, 73), (3, 1152, 259)])
def test_q4_audio_projection_on_isa_preserves_checkpoint_codes(rows, k, n):
    rng = np.random.default_rng(42)
    packed = rng.integers(0, 256, (n, k // 2), dtype=np.uint8)
    scales = rng.uniform(.01, .04, (n, k // 32)).astype(np.float32)
    inputs = rng.standard_normal((rows, k)).astype(np.float32)
    inputs[0] = 0
    weights = unpack_weights(packed, scales, None, 4, 32, k, n)
    backend = MatrixBackend(isa=True, memory_bytes=16 << 20)
    matrix = backend.cache_packed('weights', packed, scales, None, 4, 32, k, n)
    elements = Q.elements(matrix.data, 'int4', matrix.k)
    expected_codes = Q.unpack4(packed).astype(np.int16) - 8
    np.testing.assert_array_equal(elements[:n, :k], expected_codes)
    output = backend.multiply(inputs, matrix, n)
    expected = inputs @ weights.T
    assert np.linalg.norm(output - expected) / max(np.linalg.norm(expected), 1) < .025
    np.testing.assert_array_equal(output[0], np.zeros(n))
    assert backend.cache_packed('weights', packed, scales, None, 4, 32, k, n) is matrix
    assert backend.metrics['weight_cache_hits'] == 1
    assert backend.metrics['cpu_matrix_fallbacks'] == 0
    assert backend.metrics['device_runs'] == (rows + backend.cfg.act_rows - 1) // backend.cfg.act_rows


def test_audio_weights_refuse_to_overrun_reserved_ddr():
    backend = MatrixBackend(isa=True, memory_bytes=(4 << 20) + 128)
    with pytest.raises(MemoryError, match='DDR window'):
        backend.cache('large', np.zeros((256, 128), np.float32), 'int8')


def test_speech_without_a_pause_plays_as_one_clip():
    from types import SimpleNamespace

    features = np.random.default_rng(9).normal(0, .3, (20 * 6, 1282)).astype(np.float32)
    frames = np.zeros((20, 8), np.int64)
    counts = []

    def detokenize(codes, prefix):
        prefix.begin(codes)
        counts.append(codes.shape[2])
        return features[:codes.shape[2] * 6]

    stream = SpeechStream(SimpleNamespace(detokenize=detokenize))
    assert not stream.ready(19) and stream.ready(20)
    assert stream.take(frames) == b''
    assert len(stream.take(frames, final=True)) // 2 == 20 * 6 * 320
    assert counts == [20]
    expected = (np.clip(reconstruct(features) * 2, -.98, .98) * 32767).astype('<i2')
    np.testing.assert_array_equal(stream.pcm(), expected)


def test_speech_stream_cuts_at_a_sustained_pause_and_keeps_all_samples(monkeypatch):
    from types import SimpleNamespace

    # Leading silence and a short pause within speech cannot start playback.
    levels = [0.] * 19 + [.08] * 23 + [0.] * 4 + [.08] * 22 + [0.] * 19 + [.08] * 45 + [0.] * 12
    wave = np.repeat(np.array(levels, np.float32), audio_synthesis.LEVEL_WINDOW)
    frames = np.zeros((36, 8), np.int64)
    samples_per_code = audio_synthesis.STFT_PER_CODE * audio_synthesis.HOP
    model = SimpleNamespace(detokenize=lambda codes, prefix: codes.shape[2])
    monkeypatch.setattr(audio_synthesis, 'reconstruct', lambda count: wave[:count * samples_per_code])
    stream = SpeechStream(model)
    assert stream.take(frames[:20]) == b''
    first = stream.take(frames[:24])
    cut = len(first) // 2
    assert 68 * audio_synthesis.LEVEL_WINDOW < cut < 87 * audio_synthesis.LEVEL_WINDOW
    assert stream.take(frames[:28]) == b''
    assert stream.take(frames, final=True)
    assert len(stream.segments) == 2
    np.testing.assert_array_equal(stream.pcm(), (wave * 2 * 32767).astype('<i2'))


def test_phrase_trims_only_long_quiet_padding_around_intact_speech():
    window = audio_synthesis.LEVEL_WINDOW
    speech = np.r_[np.full(window, -200, dtype='<i2'), np.full(8 * window, 6000, dtype='<i2'),
                  np.full(window, 200, dtype='<i2')]
    pcm = bytes(2 * 30 * window) + speech.tobytes() + bytes(2 * 20 * window)
    assert trim_phrase_padding(pcm) == bytes(2 * 3 * window) + speech.tobytes() + bytes(2 * 5 * window)
    short = bytes(2 * window) + speech.tobytes()
    assert trim_phrase_padding(short) == short


def test_early_phrase_holds_a_short_fragment_until_more_speech_arrives():
    window = audio_synthesis.LEVEL_WINDOW
    # A short greeting is followed by a long pause and a substantive clause.
    levels = [0.] * 12 + [.08] * 20 + [0.] * 25 + [.08] * 45 + [0.] * 24
    wave = np.repeat(np.array(levels, np.float32), window)
    assert phrase_boundary(wave, 0, 57 * window) == 0
    boundary = phrase_boundary(wave, 0, len(wave))
    assert 102 * window < boundary < len(wave)


def test_incremental_overlap_add_matches_whole_reply():
    features = np.random.default_rng(7).normal(0, .2, (54, 1282)).astype(np.float32)
    expected = reconstruct(features)
    history = WaveformHistory(9)
    old = history.append(features[:18])
    stable = len(old) - audio_synthesis.ISTFT_TAIL
    np.testing.assert_array_equal(old[:stable], expected[:stable])
    history.append(features[18:30])
    np.testing.assert_array_equal(history.append(features[30:]), expected)


def test_concurrent_board_jobs_are_serialized_and_counted_per_thread():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from time import sleep

    backend = MatrixBackend(isa=True)
    backend.exchange = True
    active = Lock()

    class Link:
        def execute(self, *args):
            assert active.acquire(blocking=False), 'two callers used the board at once'
            try:
                sleep(.005)
                return (args[4][0], 1, 9), bytes(4)
            finally:
                active.release()

    backend.link = Link()
    barrier = Barrier(2)

    def run(cycles):
        barrier.wait(timeout=5)
        for _ in range(2):
            backend.execute_program([0], np.zeros(8, np.uint32), 0,
                                    np.array([cycles], np.uint32), 0, 4, label='Test')
        return backend.execution_counts()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(run, (10, 20))
    assert first['device_cycles'] == 20 and second['device_cycles'] == 40
    assert first['device_runs'] == second['device_runs'] == 2
    assert backend.metrics['device_cycles'] == 60


def test_cached_detokenizer_projects_only_new_rows():
    prefix = DetokenizerPrefix()
    output = np.empty((24, 2), np.float32)
    inputs = np.arange(36, dtype=np.float32).reshape(18, 2)
    codes = np.zeros((1, 8, 3), np.int64)
    calls = []

    def multiply(values):
        calls.append(values.copy())
        return values * 3

    prefix.begin(codes[:, :, :1])
    prefix.project('same weight', output, inputs[:6], multiply, np.array([1., 2.]))
    prefix.begin(codes)
    prefix.project('same weight', output, inputs, multiply, np.array([1., 2.]))
    np.testing.assert_array_equal(calls[1], inputs[6:])
    np.testing.assert_array_equal(output[:18], inputs * 3 + [1, 2])
    with pytest.raises(ValueError, match='extending codec prefix'):
        prefix.begin(np.ones((1, 8, 4), np.int64))


def test_c_bridge_has_no_unregistered_cpu_fallback(tmp_path):
    import ctypes
    from pathlib import Path
    import subprocess
    from tools.zu3eg.audio_runtime import NBITS_CALLBACK
    source = Path(__file__).resolve().parents[1] / 'tools/zu3eg/audio_accel.c'
    library = tmp_path / 'bridge.so'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
                    str(source), '-o', str(library)], check=True)
    bridge = ctypes.CDLL(str(library))
    bridge.otpu_audio_nbits.argtypes = [ctypes.c_void_p] * 6 + [ctypes.c_int] * 6
    result = np.zeros(2, np.float32)
    args = [result.ctypes.data, None, None, None, None, None, 1, 1, 2, 4, 32, 0]
    bridge.otpu_audio_nbits(*args)
    assert np.isnan(result).all()
    failed = NBITS_CALLBACK(lambda *args: 1)
    bridge.otpu_set_matrix_callback.argtypes = [NBITS_CALLBACK]
    bridge.otpu_set_matrix_callback(failed)
    result.fill(0)
    bridge.otpu_audio_nbits(*args)
    assert np.isnan(result).all()


@pytest.mark.parametrize('rows,k,n,bits', [(1, 2048, 513, 4), (6, 1152, 259, 4),
                                         (3, 2048, 257, 8), (1, 128, 4097, 4)])
def test_activation_reuse_keeps_projection_bits_exact(rows, k, n, bits):
    rng = np.random.default_rng(32)
    packed = rng.integers(0, 256, (n, k * bits // 8), dtype=np.uint8)
    scales = rng.uniform(.01, .04, (n, k // 32)).astype(np.float32)
    inputs = rng.standard_normal((rows, k)).astype(np.float32)
    outputs = []
    for kernel in ('baseline', 'reuse'):
        backend = MatrixBackend(isa=True, memory_bytes=32 << 20, kernel=kernel)
        matrix = backend.cache_packed('w', packed, scales, None, bits, 32, k, n)
        outputs.append(backend.multiply(inputs, matrix, n))
    np.testing.assert_array_equal(outputs[0].view(np.uint32), outputs[1].view(np.uint32))


@pytest.mark.parametrize('depth', [32, 64, 128])
def test_compiled_weight_search_matches_numpy_bytes(depth):
    from tools.zu3eg.audio_quant import quantize_int4
    rng = np.random.default_rng(45)
    values = rng.standard_normal((31, 1024)).astype(np.float32)
    values[0] = 0
    values[1, 3] = 1e20
    values[2, :64] *= 1e-5
    expected = Q.quantize_mxu(values, 'int4', depth)
    actual = quantize_int4(values, depth)
    np.testing.assert_array_equal(actual[0], expected[0])
    np.testing.assert_array_equal(actual[1], expected[1])


def test_graph_skips_only_unused_projection_branches():
    from types import SimpleNamespace
    from tools.zu3eg.audio_runtime import AudioModel
    owner = AudioModel.__new__(AudioModel)
    owner.error, owner.optimized, owner.decoder_logits = None, True, False
    owner.backend = SimpleNamespace(metrics={})
    owner.stage, owner.depth_index = 'decoder', None
    out = np.ones((1, 65536), np.float32)
    assert owner.nbits(out.ctypes.data, None, None, None, None, None, 1, 2048, 65536, 8, 32, 0) == 0
    assert not out.any()
    owner.stage, owner.depth_index = 'depthformer', 3
    out = np.ones((1, 8192), np.float32)
    assert owner.nbits(out.ctypes.data, None, None, None, None, None, 1, 2048, 8192, 4, 32, 0) == 0
    assert not out.any()
    assert owner.backend.metrics == {'skipped_decoder_heads': 1, 'skipped_depth_projections': 1}


def test_generated_local_attention_keeps_consumed_values(tmp_path):
    import ctypes as C
    import subprocess
    from tools.zu3eg.build_audio import optimize_detokenizer
    functions = []
    for layer in (2, 4, 6):
        for scores in (True, False):
            suffix = 'scores' if scores else 'attn_out'
            a, b, y = ('[4][2]', '[2][4]', '[4][4]') if scores else ('[4][4]', '[4][2]', '[4][2]')
            n, k = (4, 2) if scores else (2, 4)
            functions.append(f'''FUNC_PREFIX void node_detokenizer_layer{layer}_attn_{suffix}(
 const float A[1][1]{a}, const float B[1][1]{b}, float Y[1][1]{y}) {{
 for(int r=0;r<4;r++)for(int c=0;c<{n};c++){{double sum=0;
 for(int j=0;j<{k};j++)sum+=(double)A[0][0][r][j]*(double)B[0][0][j][c];
 Y[0][0][r][c]=(float)sum;}}
}}'''.replace('(\n ', '( '))
    source = '#include <string.h>\n#define FUNC_PREFIX\nstatic int limit;\n'
    source += 'void set_limit(int v){limit=v;}\nint otpu_audio_detokenizer_enabled(void){return limit>0;}\n'
    source += 'int otpu_audio_detokenizer_limit(int maximum){return limit>0 ? limit : maximum;}\n'
    source += optimize_detokenizer('\n'.join(functions), window=3)
    path, output = tmp_path / 'local.c', tmp_path / 'local.so'
    path.write_text(source)
    subprocess.run(['cc', '-shared', '-fPIC', '-O2', '-Wall', '-Wextra', '-Werror',
                    str(path), '-o', str(output)], check=True)
    lib = C.CDLL(str(output))
    fn = lib.node_detokenizer_layer2_attn_scores
    fn.argtypes = [C.c_void_p] * 3
    rng = np.random.default_rng(5)
    a = rng.standard_normal((4, 2)).astype(np.float32)
    b = rng.standard_normal((2, 4)).astype(np.float32)
    expected = (a.astype(np.float64) @ b.astype(np.float64)).astype(np.float32)
    actual = np.zeros((4, 4), np.float32)
    lib.set_limit(0)
    fn(a.ctypes.data, b.ctypes.data, actual.ctypes.data)
    np.testing.assert_array_equal(actual, expected)
    lib.set_limit(2)
    fn(a.ctypes.data, b.ctypes.data, actual.ctypes.data)
    np.testing.assert_array_equal(actual[0, :1], expected[0, :1])
    np.testing.assert_array_equal(actual[1, :2], expected[1, :2])
    assert not actual[2:].any()


def test_native_prefill_falls_back_and_does_not_cache_tail_as_capacity():
    from concurrent.futures import Future
    from types import SimpleNamespace
    from opentpu.compiler import CompileError
    from tools.zu3eg.audio_native import NativeLanguage
    engine = NativeLanguage.__new__(NativeLanguage)
    engine.image = SimpleNamespace(rows=4)
    engine.prefill_capacity = {}
    engine.pending = engine.pending_key = None
    def compile_body(position, rows):
        if position >= 64 and rows > 3:
            raise CompileError('Program exceeds IMEM')
        return [], None
    engine.compile_body = compile_body
    assert engine.fit_rows(0, 4) == 4
    assert engine.fit_rows(64, 4) == 3
    assert engine.fit_rows(91, 2) == 2
    assert engine.prefill_capacity[1] == 3
    pending = Future()
    pending.set_exception(CompileError('Speculative large prefill'))
    engine.pending = pending
    assert engine.fit_rows(67, 4) == 3
    assert engine.pending is None
    pending = Future()
    pending.set_exception(RuntimeError('Compiler bug'))
    engine.pending = pending
    with pytest.raises(RuntimeError, match='Compiler bug'):
        engine.fit_rows(70, 4)


@pytest.mark.parametrize(('position', 'rows'), [(64, 4), (508, 4), (512, 1), (1276, 4), (1279, 1)])
def test_lfm_audio_long_context_fits_device_imem(position, rows):
    from opentpu import target
    from opentpu.llm.lfm2 import Spec
    from tools.zu3eg.audio_matmul import TARGET, align, tensor
    from tools.zu3eg.audio_native import ATTENTION_BLOCK, language_step

    kinds = tuple('attn' if c == 'a' else 'conv' for c in 'ccaccaccacacacac')
    spec = Spec(2048, kinds, 32, 8, 64, 8192, 65536)
    cfg = target.config(TARGET)
    image = spec.image(cfg, 1280, rows=4, wformat='int4', head_format='int8')
    hidden = align(image.nbytes)
    logits = hidden + 4 * spec.hidden
    mask = align(logits + 4 * spec.vocab), 4 * cfg.MCOLS * (ATTENTION_BLOCK + 1)
    program = language_step.trace(cfg, 0, dict(
        m=image.descriptors(0), hidden=tensor(hidden, 1, spec.hidden),
        logits=tensor(logits, 1, spec.vocab), position=position, rows=rows, head=True,
        prefill_mask=mask), fit='best' if rows > 2 else 'next').finish()
    assert len(program) * 8 <= cfg.IMEM_WORDS


def test_lfm_int8_ffn_needs_no_four_bit_column_alignment():
    from opentpu import Config
    from opentpu.llm.lfm2 import Spec
    spec = Spec(128, ('conv',), 2, 1, 64, 64, 128)
    cfg = Config(D=64, MCOLS=2, ACT_BLOCKS=8, DRAM_BYTES=4 << 20)
    spec.check(cfg)
    assert spec.image(cfg, 64, wformat='int8').nbytes < cfg.DRAM_BYTES
