"""PL kernels used by the Arm speech runtime, compiled before deployment."""
from opentpu import language as ol
from opentpu.kernels.lib import rmsnorm, sigmoid, rope
from opentpu.llm import lfm2 as L
from opentpu.llm.qwen3 import _inputs_rows, _mlp
from opentpu.llm.tiled import Res, _attention_tile, _lfm2_stack


@ol.jit
def decoder_body(m, hidden, position: int, rows: int, mask):
    x, cosine, sine = _inputs_rows(m, [(0, position + r) for r in range(rows)])
    residual = Res(x)

    def mixer(lw):
        if lw.kind == L.CONV:
            x.set(L._conv_rows(x, lw, position, m.spec))
        else:
            _attention_tile(residual, lw, cosine, sine, position, rows, m.spec, 64, 1,
                            oscr=m.oscr, loop=2, amask=mask)

    def mlp(lw):
        x.set(_mlp(x, lw, m.spec))

    _lfm2_stack(m, mixer, mlp)
    ol.store(hidden, rmsnorm(x[rows - 1:rows, :], ol.load(m.g_final), m.spec.eps))


@ol.jit
def vector(x, b, y, kind: str, rows: int, cols: int, broadcast: str):
    a = ol.load(x)
    rhs = None
    if broadcast == 'scalar':
        rhs = ol.load(b)
    elif broadcast == 'column':
        rhs = ol.load(b)[None, :]
    elif broadcast == 'row':
        rhs = ol.load(b)[:, None]
    elif broadcast == 'full':
        rhs = ol.load(b)
    if kind == 'Add':
        result = a + rhs
    elif kind == 'Sub':
        result = a - rhs
    elif kind == 'Mul':
        result = a * rhs
    elif kind == 'Div':
        result = a / rhs
    elif kind == 'Sqrt':
        result = a * ol.rsqrt(a)
    elif kind == 'Sigmoid':
        result = sigmoid(a)
    elif kind == 'Relu':
        result = ol.maximum(a, 0.)
    elif kind == 'Softmax':
        weights = ol.exp2((a - ol.max(a, axis=1)[:, None]) * ol.LOG2E)
        result = weights / ol.sum(weights, axis=1)[:, None]
    elif kind == 'ReduceMean':
        result = (ol.sum(a, axis=1) * (1. / cols)).reshape(rows, 1)
    elif kind == 'RMSNorm':
        result = rmsnorm(a, ol.load(b), 1e-5)
    elif kind == 'Dot':
        result = ol.sum(a * rhs, axis=1).reshape(rows, 1)
    else:
        raise ValueError(kind)
    ol.store(y, result)


@ol.jit
def rotate_heads(x, cosine, sine, out, heads: int):
    ol.store(out, rope(ol.load(x), ol.load(cosine), ol.load(sine)))


@ol.jit
def float_matmul(a, bt, out, m: int, n: int, k: int):
    # Keep attention activations in FP32. Quantized learned weights use the MXU.
    for r in ol.range(m):
        x = ol.load(a[r:r + 1, :])
        for c in ol.range(n):
            w = ol.load(bt[c:c + 1, :])
            ol.store(out[r:r + 1, c:c + 1], ol.sum(x * w, axis=1).reshape(1, 1))
