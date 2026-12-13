"""Fused board kernels preserve the previous FP32 operation order."""
import numpy as np
import pytest

from opentpu import language as ol,target
from opentpu.compiler import Tensor,Affine
from opentpu.isasim import Machine
from opentpu.kernels.lib import rmsnorm,rope
from tools.zu3eg.audio_matmul import TARGET,tensor
from tools.zu3eg.audio_matmul import projection_resident
from tools.zu3eg.board_audio_kernels import (
    depth_input,detokenizer_attention,float_matmul,vector,short_convolution,fused_swiglu,detokenizer_mlp)


@ol.jit
def serial_float_matmul(a,bt,out,m: int,n: int,k: int):
    for row in ol.range(m):
        x=ol.load(a[row:row+1,:])
        for column in ol.range(n):
            w=ol.load(bt[column:column+1,:])
            ol.store(out[row:row+1,column:column+1],ol.sum(x*w,axis=1).reshape(1,1))


@ol.jit
def serial_attention(query,current_key,keys,values_t,q_gamma,k_gamma,cosine,sine,
                     out,key_out,valid: int,temp_base: int=0):
    c,s=ol.load(cosine),ol.load(sine)
    q=rope(rmsnorm(ol.load(query),ol.load(q_gamma),1e-5),c,s)
    key=rope(rmsnorm(ol.load(current_key),ol.load(k_gamma),1e-5),c,s)
    ol.store(key_out,key)
    qtemp=tensor(temp_base+524288,2,32)
    ktemp=tensor(temp_base+528384,30,32)
    scores=tensor(temp_base+532480,2,30)
    scalar=Tensor(Affine(temp_base+536576),(1,),(1,))
    ol.store(scalar,ol.full([1],.1767766922712326))
    for head in ol.static_range(8):
        ol.store(qtemp,q[head*2:head*2+2,:])
        history=ol.load(keys[head*30:head*30+30,:])
        history[valid-1:valid,:].set(key[head:head+1,:])
        ol.store(ktemp,history)
        serial_float_matmul.fn(qtemp,ktemp,scores,2,30,32)
        vector.fn(scores,scalar,scores,'Mul',2,30,'scalar')
        if valid<30:
            s=ol.load(scores)
            s[:,valid:].set(float('-inf'))
            ol.store(scores,s)
        vector.fn(scores,scalar,scores,'Softmax',2,30,'none')
        serial_float_matmul.fn(scores,values_t[head*32:head*32+32,:],out[head*2:head*2+2,:],2,32,30)


def attention_inputs(valid):
    rng=np.random.default_rng(valid)
    cfg=target.config(TARGET,DRAM_BYTES=1<<20)
    arguments=dict(query=tensor(0,16,32),current_key=tensor(2048,8,32),
        keys=tensor(65536,240,32),values_t=tensor(131072,256,30),
        q_gamma=Tensor(Affine(196608),(32,),(1,)),
        k_gamma=Tensor(Affine(196736),(32,),(1,)),
        cosine=Tensor(Affine(196864),(16,),(1,)),
        sine=Tensor(Affine(196992),(16,),(1,)),
        out=tensor(262144,16,32),key_out=tensor(266240,8,32),valid=valid)
    memory=np.zeros(1<<20,np.uint8)
    for address,shape in ((0,(16,32)),(2048,(8,32)),(65536,(240,32)),(131072,(256,30))):
        values=rng.normal(0,.2,size=shape).astype('<f4')
        memory[address:address+values.nbytes]=values.reshape(-1).view(np.uint8)
    for address in (196608,196736):
        values=rng.uniform(.8,1.2,32).astype('<f4')
        memory[address:address+values.nbytes]=values.view(np.uint8)
    angles=rng.normal(size=16)
    for address,values in ((196864,np.cos(angles)),(196992,np.sin(angles))):
        values=values.astype('<f4')
        memory[address:address+values.nbytes]=values.view(np.uint8)
    return cfg,arguments,memory


@pytest.mark.parametrize('valid',[1,7,29,30])
def test_resident_attention_matches_separate_programs_bit_for_bit(valid):
    cfg,arguments,memory=attention_inputs(valid)
    outputs=[]
    for kernel in (serial_attention,detokenizer_attention):
        code=kernel.trace(cfg,0,arguments).finish()
        model=Machine(cfg,[code],[memory]).run(max_steps=1<<23)
        outputs.append((model.slices[0].dram[262144:264192].copy(),
                        model.slices[0].dram[266240:267264].copy()))
    for expected,actual in zip(*outputs):
        np.testing.assert_array_equal(actual,expected)


@ol.jit
def serial_swiglu(a,b,out):
    temp=Tensor(Affine(65536),a.shape,a.strides)
    vector.fn(a,b,temp,'Sigmoid',a.shape[0],2304,'none')
    vector.fn(a,temp,temp,'Mul',a.shape[0],2304,'full')
    vector.fn(temp,b,out,'Mul',a.shape[0],2304,'full')


@pytest.mark.parametrize('rows',[1,2,4,6])
def test_fused_swiglu_is_the_same_bits(rows):
    cfg=target.config(TARGET,DRAM_BYTES=1<<20)
    rng=np.random.default_rng(rows)
    memory=np.zeros(1<<20,np.uint8)
    args=dict(a=tensor(0,rows,2304),b=tensor(131072,rows,2304),out=tensor(262144,rows,2304))
    for address in (0,131072):
        values=rng.normal(size=(rows,2304)).astype('<f4')
        memory[address:address+values.nbytes]=values.reshape(-1).view(np.uint8)
    expected=[]
    for kernel in (serial_swiglu,fused_swiglu):
        code=kernel.trace(cfg,0,args,fit='best').finish()
        machine=Machine(cfg,[code],[memory]).run(max_steps=1<<22)
        expected.append(machine.slices[0].dram[262144:262144+rows*2304*4].copy())
    np.testing.assert_array_equal(*expected)


@ol.jit
def serial_mlp(x,gamma,gate,up,down,out,temp_base: int=1048576):
    rows=x.shape[0]
    normalized=tensor(temp_base+65536,rows,512)
    g=tensor(temp_base+98304,rows,2304)
    u=tensor(temp_base+163840,rows,2304)
    scratch=tensor(temp_base+229376,rows,2304)
    padded=tensor(temp_base+294912,rows,3072)
    y=tensor(temp_base+393216,rows,512)
    ol.store(normalized,rmsnorm(ol.load(x),ol.load(gamma),1e-5))
    projection_resident.fn(normalized,gate,g,2304,512)
    projection_resident.fn(normalized,up,u,2304,512)
    vector.fn(g,u,scratch,'Sigmoid',rows,2304,'none')
    vector.fn(g,scratch,scratch,'Mul',rows,2304,'full')
    vector.fn(scratch,u,scratch,'Mul',rows,2304,'full')
    activation=ol.zeros([rows,3072])
    activation[:,0:2304].set(ol.load(scratch))
    ol.store(padded,activation)
    del activation
    projection_resident.fn(padded,down,y,512,1024)
    ol.store(out,ol.load(x)+ol.load(y))


@pytest.fixture(scope='module')
def mlp_data():
    from opentpu.compiler import QTensor
    from tools.zu3eg.audio_quant import quantize_int4
    cfg=target.config(TARGET,DRAM_BYTES=16<<20)
    memory=np.zeros(cfg.DRAM_BYTES,np.uint8)
    rng=np.random.default_rng(22)
    args={}
    for name,address,scale,n,k in (('gate',4<<20,5<<20,2304,512),
                                   ('up',6<<20,7<<20,2304,512),
                                   ('down',8<<20,10<<20,512,3072)):
        weights=rng.normal(0,.04,(n,k)).astype(np.float32)
        if name=='down':weights[:,2304:]=0
        q,s=quantize_int4(weights)
        memory[address:address+q.nbytes]=q.reshape(-1)
        memory[scale:scale+s.nbytes]=s.reshape(-1)
        args[name]=QTensor.weight(address,scale,n,k,'int4',64)
    gamma=rng.uniform(.9,1.1,512).astype('<f4')
    memory[65536:65536+gamma.nbytes]=gamma.view(np.uint8)
    x=rng.normal(size=(6,512)).astype('<f4')
    memory[:x.nbytes]=x.reshape(-1).view(np.uint8)
    return cfg,memory,args


@pytest.mark.parametrize('rows',[1,6])
def test_fused_mlp_preserves_quantization_and_residual_bits(mlp_data,rows):
    cfg,memory,args=mlp_data
    args=dict(args,x=tensor(0,rows,512),gamma=Tensor(Affine(65536),(512,),(1,)),
              out=tensor(262144,rows,512))
    outputs=[]
    for kernel in (serial_mlp,detokenizer_mlp):
        code=kernel.trace(cfg,0,args,fit='best').finish()
        machine=Machine(cfg,[code],[memory]).run(max_steps=1<<24)
        outputs.append(machine.slices[0].dram[262144:262144+rows*512*4].copy())
    np.testing.assert_array_equal(*outputs)


@pytest.mark.parametrize('m,k,n',[(2,32,30),(2,30,32),(64,64,127),(64,64,64)])
def test_resident_float_product_preserves_reduction_order(m,k,n):
    cfg=target.config(TARGET,DRAM_BYTES=1<<20)
    rng=np.random.default_rng(m+k+n)
    memory=np.zeros(cfg.DRAM_BYTES,np.uint8)
    for address,shape in [(0,(m,k)),(65536,(n,k))]:
        values=rng.normal(size=shape).astype('<f4')
        memory[address:address+values.nbytes]=values.reshape(-1).view(np.uint8)
    args=dict(a=tensor(0,m,k),bt=tensor(65536,n,k),out=tensor(131072,m,n),m=m,k=k,n=n)
    outputs=[]
    for kernel in (serial_float_matmul,float_matmul):
        code=kernel.trace(cfg,0,args,fit='best').finish()
        machine=Machine(cfg,[code],[memory]).run(max_steps=1<<22)
        outputs.append(machine.slices[0].dram[131072:131072+m*n*4].copy())
    np.testing.assert_array_equal(*outputs)


@ol.jit
def serial_short_convolution(projected,previous,taps,out,rows: int):
    history=ol.load(previous)
    for row in ol.static_range(rows):
        x,w=ol.load(projected[row:row+1,:]),ol.load(taps)
        update=x[:,0:512]*x[:,1024:1536]
        parts=[history[0:1,:]*w[0:1,:],history[1:2,:]*w[1:2,:],update*w[2:3,:]]
        ol.store(out[row:row+1,:],((parts[0]+parts[1])+parts[2])*x[:,512:1024])
        history[0:1,:].set(history[1:2,:])
        history[1:2,:].set(update)
    ol.store(previous,history)


@pytest.mark.parametrize('rows',[1,2,4,6])
def test_fused_short_convolution_preserves_output_and_causal_state(rows):
    cfg=target.config(TARGET,DRAM_BYTES=1<<20)
    rng=np.random.default_rng(rows)
    memory=np.zeros(cfg.DRAM_BYTES,np.uint8)
    for address,shape in [(0,(rows,1536)),(65536,(2,512)),(131072,(3,512))]:
        values=rng.normal(size=shape).astype('<f4')
        memory[address:address+values.nbytes]=values.reshape(-1).view(np.uint8)
    args=dict(projected=tensor(0,rows,1536),previous=tensor(65536,2,512),
              taps=tensor(131072,3,512),out=tensor(262144,rows,512),rows=rows)
    outputs=[]
    for kernel in (serial_short_convolution,short_convolution):
        code=kernel.trace(cfg,0,args,fit='best').finish()
        machine=Machine(cfg,[code],[memory]).run(max_steps=1<<22)
        outputs.append(np.concatenate((machine.slices[0].dram[65536:65536+4096],
            machine.slices[0].dram[262144:262144+rows*512*4])))
    np.testing.assert_array_equal(*outputs)


@pytest.mark.parametrize('offset',[0,512<<10])
def test_staged_projection_selects_the_requested_buffer(mlp_data,offset):
    from dataclasses import replace
    from opentpu.compiler import RunVar,arg_words
    cfg,memory,args=mlp_data
    memory=memory.copy()
    # Distinct buffers catch a stale ARG7 value as well as a bad output address.
    memory[512<<10:(512<<10)+6*512*4]=memory[:6*512*4]
    io=RunVar('io_offset',bound=(512<<10)+1)
    x=tensor(0,6,512)
    out=tensor(1<<20,6,2304)
    code=projection_resident.trace(cfg,0,dict(x=replace(x,base=x.base+io),
        weight=args['gate'],out=replace(out,base=out.base+io),n_tile=2304,k_tile=512)).finish()
    words=arg_words(code.run_args,{'io_offset':offset})
    assert words==[0]*7+[offset]
    staged=Machine(cfg,[code],[memory],args=words).run(max_steps=1<<22)
    reference=projection_resident.trace(cfg,0,dict(x=x,weight=args['gate'],out=out,
        n_tile=2304,k_tile=512)).finish()
    expected=Machine(cfg,[reference],[memory]).run(max_steps=1<<22)
    np.testing.assert_array_equal(staged.slices[0].dram[(1<<20)+offset:(1<<20)+offset+6*2304*4],
        expected.slices[0].dram[1<<20:(1<<20)+6*2304*4])


@pytest.mark.parametrize('book',[0,1,7])
def test_depth_prologue_keeps_fp32_order_and_writes_the_native_input_tile(book):
    from opentpu.compiler import RunVar,arg_words
    cfg=target.config(TARGET,DRAM_BYTES=1<<20)
    rng=np.random.default_rng(book)
    memory=np.zeros(cfg.DRAM_BYTES,np.uint8)
    values=[]
    for address in (0,65536,131072):
        x=rng.normal(size=(1,1024)).astype('<f4')
        memory[address:address+x.nbytes]=x.reshape(-1).view(np.uint8)
        values.append(x)
    offset=RunVar('previous_embedding',bound=65537)
    code=depth_input.trace(cfg,0,dict(projected=tensor(0,1,1024),bias=tensor(65536,1,1024),
        previous=Tensor(Affine(65536)+offset,(1,1024),(1024,1)),book=book,tmem=0)).finish()
    model=Machine(cfg,[code],[memory],args=arg_words(code.run_args,{'previous_embedding':65536})).run()
    expected=values[0]+values[1]
    if book:expected=expected+values[2]
    actual=model.slices[0].tmem[:1024].view('<f4').reshape(1,1024)
    np.testing.assert_array_equal(actual,expected)
