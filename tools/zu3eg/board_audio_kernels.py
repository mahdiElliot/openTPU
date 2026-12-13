"""PL kernels used by the Arm speech runtime, compiled before deployment."""
from opentpu import language as ol
from opentpu import isa as I
from opentpu.compiler import Affine, current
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
    if m*k+n*k+m*n <= ol.tmem_words()//2:
        x,w = ol.load(a),ol.load(bt)
        result = ol.empty([m,n],dense=True)
        for c in ol.range(n):
            _resident_dot(result,x,w,k,dst_offset=c,right_offset=c*w.rs,
                rows=m,dst_stride=result.rs,left_stride=x.rs)
        ol.store(out,result)
    else:
        for r in ol.range(m):
            x = ol.load(a[r:r + 1, :])
            for c in ol.range(n):
                w = ol.load(bt[c:c + 1, :])
                ol.store(out[r:r + 1, c:c + 1], ol.sum(x * w, axis=1).reshape(1, 1))


def _resident_dot(destination, left, right, cols, *, dst_offset=0, left_offset=0,
                  right_offset=0,rows=1,dst_stride=0,left_stride=0,right_stride=0):
    """Write a scalar RDOT directly into a resident tile using affine addresses."""
    builder = current()
    builder.check_live(destination,left,right)
    rd,dst = builder.addr(Affine(destination.base)+dst_offset)
    ra,a = builder.addr(Affine(left.base)+left_offset)
    rb,b = builder.addr(Affine(right.base)+right_offset)
    builder.emit(I.vop(I.V_RDOT,dst,a,b,rows,cols,dst_stride,left_stride,right_stride,I.B_FULL,
                       ra=rd,rb=ra,rc=rb,comment='resident FP32 attention dot'))
    builder.bump_version(destination.buf)


def _resident_attention(q,k,vt,valid,new_key=None):
    result = ol.empty([16,32],dense=True)
    for head in ol.range(8):
        if new_key is not None:
            builder=current()
            rd,destination=builder.addr(Affine(k.base)+(head*30+valid-1)*k.rs)
            ra,source=builder.addr(Affine(new_key.base)+head*new_key.rs)
            builder.emit(I.vop(I.V_COPY,destination,source,0,1,32,0,0,0,
                ra=rd,rb=ra,comment='append rotated FP32 key'))
            builder.bump_version(k.buf)
        scores = ol.empty([2,30],dense=True)
        for token in ol.range(30):
            _resident_dot(scores,q,k,32,dst_offset=token,
                left_offset=head*2*q.rs,right_offset=(head*30+token)*k.rs,
                rows=2,dst_stride=scores.rs,left_stride=q.rs)
        scaled = scores*.1767766922712326
        if valid<30:
            scaled[:,valid:].set(float('-inf'))
        probability = ol.exp2((scaled-ol.max(scaled,axis=1)[:,None])*ol.LOG2E)
        probability = probability/ol.sum(probability,axis=1)[:,None]
        for row in ol.static_range(2):
            _resident_dot(result,vt,probability,30,
                dst_offset=(head*2+row)*result.rs,
                left_offset=head*32*vt.rs,right_offset=row*probability.rs,
                rows=32,dst_stride=1,left_stride=vt.rs)
    return result


@ol.jit
def resident_attention(query, keys, values_t, out, valid: int):
    """Sixteen query heads attend to eight FP32 KV windows entirely in TMEM."""
    result = _resident_attention(ol.load(query),ol.load(keys),ol.load(values_t),valid)
    ol.store(out,result)


@ol.jit
def detokenizer_attention(query,current_key,keys,values_t,q_gamma,k_gamma,cosine,sine,
                          out,key_out,valid: int):
    """Normalize, rotate and attend without intermediate DDR round trips."""
    c,s = ol.load(cosine),ol.load(sine)
    q = rope(rmsnorm(ol.load(query),ol.load(q_gamma),1e-5),c,s)
    key = rope(rmsnorm(ol.load(current_key),ol.load(k_gamma),1e-5),c,s)
    result = _resident_attention(q,ol.load(keys),ol.load(values_t),valid,key)
    ol.store(out,result)
    ol.store(key_out,key)


@ol.jit
def fused_swiglu(a, b, out):
    x,y = ol.load(a),ol.load(b)
    ol.store(out,(x*sigmoid(x))*y)


@ol.jit
def short_convolution(projected,previous,taps,out,rows: int):
    x,history,w = ol.load(projected),ol.load(previous),ol.load(taps)
    p0,p1 = history[0:1,:],history[1:2,:]
    result = ol.empty([rows,512],dense=True)
    for row in ol.static_range(rows):
        current = x[row:row+1,:]
        update = current[:,0:512]*current[:,1024:1536]
        value = (p0*w[0:1,:]+p1*w[1:2,:])+update*w[2:3,:]
        result[row:row+1,:].set(value*current[:,512:1024])
        p0,p1 = p1,update
    ol.store(out,result)
    ol.store(previous[0:1,:],p0)
    ol.store(previous[1:2,:],p1)


@ol.jit
def detokenizer_mlp(x,gamma,gate,up,down,out):
    """Pipeline projections with SiLU while retaining the original 1024-wide quantizers."""
    residual=ol.load(x)
    xs=ol.quantize(rmsnorm(residual,ol.load(gamma),1e-5),free=True)
    starts=list(range(0,2304,1024))

    def gate_up(first):
        last=min(first+1024,2304)
        return ol.dot(xs,gate[first:last,:]),ol.dot(xs,up[first:last,:])

    following=gate_up(0)
    result=ol.zeros([x.shape[0],512])
    for i,first in enumerate(starts):
        g,u=following
        if i+1<len(starts):
            following=gate_up(starts[i+1])
        activation=(g*sigmoid(g))*u
        if first+1024>2304:
            padded=ol.zeros([x.shape[0],1024])
            padded[:,0:2304-first].set(activation)
            operand=ol.quantize(padded,free=True)
        else:
            operand=ol.quantize(activation,free=True)
        ol.dot(operand,down[:,first:first+1024],acc=result)
    ol.store(out,residual+result)


@ol.jit
def depth_input(projected,bias,previous,book: int,tmem: int):
    """Prepare the next codebook's input directly in the depth decoder's TMEM."""
    value=ol.load(projected)+ol.load(bias)
    if book:
        value=value+ol.load(previous)
    builder=current()
    builder.check_live(value)
    builder.emit(I.vop(I.V_COPY,tmem,value.base,0,1,1024,0,0,0,
                       comment='depth input stays in TMEM across the fused prologue'))
