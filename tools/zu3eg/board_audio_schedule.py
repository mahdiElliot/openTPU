"""Compile bounded PL schedules for the resident Arm audio service.

The two staging slots occupy the existing input/output reserve. Matrix weights
and quantizer boundaries remain unchanged. All programs fit the qualified IMEM.
"""
from dataclasses import replace
import math

import numpy as np

from opentpu import isa as I
from opentpu.compiler import Affine, CompileError, QTensor, RunVar, Tensor, arg_words
from .audio_matmul import projection_resident, tensor
from .board_audio_kernels import (
    depth_input,detokenizer_attention,detokenizer_mlp,float_matmul,short_convolution,vector)

STAGING_STRIDE = 512 << 10
BATCH_ROWS = (1, 2, 4, 6)
VECTOR_ROWS = (1, 2, 4, 6, 8, 16, 32, 64, 128, 256)


def read_program(backend, descriptor):
    if backend.cfg.SEQ_WC:
        raise ValueError('Resident schedule recovery requires the qualified scoreboard target')
    address, count = descriptor
    backend.file.flush()
    backend.file.seek(address)
    words = np.frombuffer(backend.file.read(count*32), '<u4').reshape(count, 8)
    return [I.Instr.decode(row) for row in words]


def native_matrix(backend, metadata):
    """Recover native layout from the original program, including older images."""
    if 'address' not in metadata:
        mm = next(i for i in read_program(backend, metadata['programs'][5]) if i.op == I.MM)
        if mm.ra not in (0, 1) or mm.rb not in (0, 2):
            raise ValueError('Unexpected native matrix address registers')
        metadata.update(address=mm.w[0], scale_address=mm.w[1],
                        fmt={I.W8: 'int8', I.W4I: 'int4'}[(mm.flags >> I.WF_SHIFT) & 3],
                        k_tile=((mm.w[3] >> 16)&255)*backend.cfg.D)
    return QTensor.weight(metadata['address'], metadata['scale_address'],
                          metadata['n'], metadata['k'], metadata['fmt'], backend.cfg.D)


def _append_reductions(backend,config):
    inp, out = config['input'], config['output']
    for entry in config['vectors']:
        if entry['key'][0]!='MatMul':
            continue
        _,m,k,n=entry['key']
        code=float_matmul.trace(backend.cfg,0,dict(a=tensor(inp,m,k),
            bt=tensor(inp+(256<<10),n,k),out=tensor(out,m,n),m=m,n=n,k=k),
            fit='best').finish()
        entry['code']=entry['one']=backend.program(code)
        entry['batches']=[(1,entry['code'])]
    config['fused_attention'] = []
    for valid in range(1,31):
        code = detokenizer_attention.trace(backend.cfg,0,dict(
            query=tensor(inp,16,32),current_key=tensor(inp+2048,8,32),
            keys=tensor(inp+65536,240,32),values_t=tensor(inp+131072,256,30),
            q_gamma=Tensor(Affine(inp+196608),(32,),(1,)),
            k_gamma=Tensor(Affine(inp+196736),(32,),(1,)),
            cosine=Tensor(Affine(inp+196864),(16,),(1,)),
            sine=Tensor(Affine(inp+196992),(16,),(1,)),
            out=tensor(out,16,32),key_out=tensor(out+4096,8,32),valid=valid),
            fit='best').finish()
        config['fused_attention'].append(backend.program(code))


def _append_depth_inputs(backend,config):
    # Immutable per-book data no longer travels through the Arm staging buffer.
    angles=[[book*math.pow(1e6,-j/16) for j in range(16)] for book in range(8)]
    rope=np.array([[[math.cos(a) for a in row],[math.sin(a) for a in row]]
                   for row in angles],'<f4')
    rope_address=backend.append(rope)
    depth_base=config['depth_base']
    io={name:depth_base+offset for name,offset in config['depth_io'].items()}
    result=[]
    for book,descriptor in enumerate(config['depth_programs']):
        body=read_program(backend,descriptor)
        load=next(i for i in body if i.op==I.LD and i.w[0]==io['x'])
        if load.ra or load.rb or load.w[2]!=1024:
            raise ValueError('Unexpected depth input load')
        offset=RunVar('previous_embedding',bound=2049*4096)
        previous=Tensor(Affine(config['arrays']['depth_embeddings']+max(0,book-1)*2049*4096)+offset,
                        (1,1024),(1024,1))
        prologue=depth_input.trace(backend.cfg,0,dict(
            projected=tensor(config['output']+book*4096,1,1024),
            bias=tensor(config['arrays']['depth_bias']+book*4096,1,1024),
            previous=previous,book=book,tmem=load.w[1])).finish()
        if arg_words(prologue.run_args,{'previous_embedding':4096}) != ([0]*7+[4096] if book else [0]*8):
            raise ValueError('Unexpected depth embedding argument assignment')
        for instruction in body:
            if instruction.op!=I.LD or instruction.ra:
                continue
            if instruction.w[0]==io['cos']:
                instruction.w[0]=rope_address+book*128
            elif instruction.w[0]==io['sin']:
                instruction.w[0]=rope_address+book*128+64
            elif instruction.w[0]==io['gf']:
                instruction.w[0]=config['arrays']['depth_norms']+book*4096
        # The removed load is outside every hardware loop. Their relative body
        # lengths remain valid, and the original arithmetic/order is retained.
        body.remove(load)
        result.append(backend.program(list(prologue[:-1])+body))
    config['depth_scheduled_programs']=result
    projection=read_program(backend,config['depth_projection'][0])
    for instruction in projection:
        if instruction.op==I.LD and config['input']<=instruction.w[0]<config['input']+8192:
            if instruction.ra:
                raise ValueError('Unexpected dynamic depth projection input')
            instruction.w[0]+=config['language_hidden']-config['input']
    config['depth_projection_direct']=backend.program(projection)
    config['depth_rope']=rope_address


def append_schedules(backend, config):
    version=config.get('schedule_version',0)
    if version>=3:
        return
    start = backend.next
    if version:
        if version<2:
            _append_reductions(backend,config)
        _append_depth_inputs(backend,config)
        config.update(schedule_version=3,
            schedule_program_bytes=config['schedule_program_bytes']+backend.next-start)
        return
    inp, out = config['input'], config['output']
    print('COMPILING_PL_SCHEDULES', flush=True)
    matrices = {m['source']: (m, native_matrix(backend, m)) for m in config['matrices']}

    # A run-time offset selects either staging slot without reloading IMEM.
    for index, (metadata, weight) in enumerate(matrices.values()):
        programs = []
        for rows in range(1, 7):
            offset = RunVar('io_offset', bound=STAGING_STRIDE+1)
            x = replace(tensor(inp, rows, metadata['k']), base=Affine(inp)+offset)
            y = replace(tensor(out, rows, metadata['n']), base=Affine(out)+offset)
            n_tile = next(v for v in range(min(4096, metadata['n']), 255, -256)
                          if metadata['n'] % v == 0)
            code = projection_resident.trace(backend.cfg, 0, dict(x=x, weight=weight, out=y,
                n_tile=n_tile, k_tile=metadata['k_tile'])).finish()
            if arg_words(code.run_args, {'io_offset': STAGING_STRIDE}) != [0]*7+[STAGING_STRIDE]:
                raise ValueError('Unexpected projection argument assignment')
            programs.append(backend.program(code))
        metadata['programs'] = programs
        if index % 40 == 0:
            print('COMPILED_STAGED_MATRICES', index, flush=True)

    # Each tail uses the largest fitting prepared batch instead of one launch per row.
    for entry in config['vectors']:
        key = entry['key']
        if key[0] == 'MatMul':
            continue
        kind, cols, mode = key
        batches = []
        for rows in VECTOR_ROWS:
            if kind == 'Dot' and rows*cols > 4096:
                continue
            shape = {'none':(1,), 'scalar':(1,), 'column':(cols,),
                     'row':(rows,), 'full':(rows,cols)}[mode]
            try:
                code = vector.trace(backend.cfg, 0, dict(x=tensor(inp,rows,cols),
                    b=Tensor(Affine(inp+(256<<10)),shape,(cols,1) if mode=='full' else (1,)),
                    y=tensor(out,rows,1 if kind in ('ReduceMean','Dot') else cols),
                    kind=kind,rows=rows,cols=cols,broadcast=mode),fit='best').finish()
            except CompileError as error:
                if not str(error).startswith('TMEM exhausted'):
                    raise
                continue
            batches.append((rows,backend.program(code)))
        if not batches or batches[0][0] != 1:
            raise ValueError(f'No single-row vector kernel for {key}')
        entry.update(rows=batches[-1][0],code=batches[-1][1],one=batches[0][1],
                     batches=batches)

    _append_reductions(backend,config)
    _append_depth_inputs(backend,config)

    config['fused_convolution'] = []
    for rows in BATCH_ROWS:
        code = short_convolution.trace(backend.cfg,0,dict(projected=tensor(inp,rows,1536),
            previous=tensor(inp+65536,2,512),taps=tensor(inp+131072,3,512),
            out=tensor(out,rows,512),rows=rows),fit='best').finish()
        config['fused_convolution'].append(backend.program(code))

    config['fused_mlp'] = []
    for layer in range(8):
        stem = f'tensor_detokenizer__body__lfm_layers_{layer}_'
        norm = config['params'][stem+'ffn_norm_weight']['address']
        source = config['params'][stem+'w1_weight_Q4']['address']
        args = {name:matrices[config['params'][stem+field+'_weight_Q4']['address']][1]
                for name,field in (('gate','w1'),('up','w3'),('down','w2'))}
        programs = []
        for rows in BATCH_ROWS:
            code = detokenizer_mlp.trace(backend.cfg,0,dict(args,x=tensor(inp,rows,512),
                gamma=Tensor(Affine(norm),(512,),(1,)),out=tensor(out,rows,512)),
                fit='best').finish()
            programs.append(backend.program(code))
        config['fused_mlp'].append(dict(source=source,programs=programs))

    # The ISA loops are relative. A head can follow the decoder's final store in
    # the same program, as in NativeLanguage.compile, eliminating a service stop.
    head = read_program(backend,config['language_head'])
    for field in ('decoder','prefill'):
        result = []
        for descriptor in config[field]:
            body = read_program(backend,descriptor)
            if body[-1].op != I.HALT:
                raise ValueError('Decoder program lacks its final halt')
            combined = body[:-1]+head
            result.append(backend.program(combined) if len(combined)*8<=backend.cfg.IMEM_WORDS
                          else (0,0))
        config[field+'_with_head'] = result
    config.update(schedule_version=3,staging_stride=STAGING_STRIDE,
                  schedule_program_bytes=backend.next-start)
    print('PL_SCHEDULES_COMPLETE',backend.next-start,flush=True)
