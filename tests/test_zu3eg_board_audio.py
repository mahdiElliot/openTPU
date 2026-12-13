"""The board runtime accepts media and text, and keeps neural tensors on the board."""
from types import SimpleNamespace
import json
import struct

import numpy as np
import pytest

from opentpu import target
from opentpu.compiler import Tensor, Affine
from opentpu.isasim import Machine
from tools.zu3eg.audio_matmul import TARGET, tensor
from tools.zu3eg.board_audio_build import compact_activation_sizes
from tools.zu3eg.board_audio_kernels import vector, float_matmul


def test_unused_graph_activations_are_removed_for_both_size_encodings():
    text = '\n'.join([
        'activation_sizes_0[0] = 123 * sizeof(float); // tensor_decoder__body__scores',
        'activation_sizes_0[1] = 44u; // tensor_detokenizer__body__scores',
        'activation_sizes_0[2] = 100 * sizeof(float); // tensor_speech__body__scores',
    ])
    actual = compact_activation_sizes(text)
    assert 'activation_sizes_0[0] = 0;' in actual
    assert 'activation_sizes_0[1] = 0;' in actual
    assert 'activation_sizes_0[2] = 100 * sizeof(float);' in actual


@pytest.mark.parametrize('kind,cols', [('RMSNorm', 32), ('Dot', 9), ('Softmax', 30)])
def test_board_vector_kernels_follow_their_float_operations(kind, cols):
    cfg = target.config(TARGET, DRAM_BYTES=1 << 20)
    rng = np.random.default_rng(18)
    x = rng.normal(size=(2, cols)).astype('<f4')
    gamma = rng.normal(size=cols).astype('<f4')
    mode = 'column' if kind != 'Softmax' else 'none'
    code = vector.trace(cfg, 0, dict(x=tensor(0,2,cols),
        b=Tensor(Affine(32768),(cols,),(1,)),y=tensor(65536,2,1 if kind=='Dot' else cols),
        kind=kind,rows=2,cols=cols,broadcast=mode)).finish()
    data = np.zeros(1 << 20, np.uint8)
    data[:x.nbytes] = x.reshape(-1).view(np.uint8)
    data[32768:32768+gamma.nbytes] = gamma.view(np.uint8)
    model = Machine(cfg,[code],[data]).run(max_steps=1 << 20)
    count = 2 if kind=='Dot' else 2*cols
    actual = model.slices[0].dram[65536:65536+4*count].view('<f4')
    if kind=='RMSNorm':
        expected = x / np.sqrt(np.mean(x*x,axis=1,keepdims=True)+1e-5)*gamma
    elif kind=='Dot':
        expected = np.sum(x*gamma,axis=1)
    else:
        exp = np.exp(x-np.max(x,axis=1,keepdims=True))
        expected = exp/np.sum(exp,axis=1,keepdims=True)
    np.testing.assert_allclose(actual, expected.reshape(-1), rtol=3e-5, atol=1e-6)


def test_fp32_attention_product_does_not_quantize_its_inputs():
    cfg = target.config(TARGET,DRAM_BYTES=1<<20)
    rng = np.random.default_rng(7)
    a,b = rng.normal(size=(2,32)).astype('<f4'),rng.normal(size=(30,32)).astype('<f4')
    code = float_matmul.trace(cfg,0,dict(a=tensor(0,2,32),bt=tensor(4096,30,32),
        out=tensor(65536,2,30),m=2,n=30,k=32)).finish()
    memory = np.zeros(1<<20,np.uint8)
    memory[:a.nbytes]=a.reshape(-1).view(np.uint8)
    memory[4096:4096+b.nbytes]=b.reshape(-1).view(np.uint8)
    model=Machine(cfg,[code],[memory]).run(max_steps=1<<20)
    actual=model.slices[0].dram[65536:65536+240].view('<f4').reshape(2,30)
    np.testing.assert_allclose(actual,a@b.T,rtol=1e-5,atol=4e-6)


def test_board_client_sends_one_request_and_receives_tokens_and_pcm(tmp_path):
    from tools.zu3eg.board_audio import BoardVoiceSession, REQUEST_ADDRESS
    seen,events=[],[]
    report = dict(complete=True,audio_frames=1,wall_seconds=1.,turn_complete=True,
                  context_capacity=1280,context_used=20,execution='FPGA PL and Arm PS',
                  pc_inference=False)
    incoming=iter([(2,b'Hello'),(3,bytes(3840)),(4,json.dumps(report).encode())])
    class Link:
        def write(self,address,value):
            assert address==REQUEST_ADDRESS
            seen.append(('write',value))
        def request(self,op,address,bytes):
            seen.append((op,address,bytes))
            if op==22:return b''
            kind,payload=next(incoming)
            return struct.pack('<2I',kind,len(payload))+payload
    session=BoardVoiceSession(output_directory=tmp_path,on_event=events.append)
    session.link=Link()
    result=session.reply(prompt='Hello',stream_audio=True)
    assert result['pc_inference'] is False
    assert {r[0] for r in seen if r[0]!='write'}=={21,22}
    assert [event['kind'] for event in events]==['text','speech']
    assert result['output_audio_seconds']==.08


def test_board_client_assembles_network_fragments_into_complete_phrases(tmp_path):
    from tools.zu3eg.board_audio import BoardVoiceSession
    events=[]
    packets=iter([(2,b'Hello'),(3,b'\x01\x00'*10),(3,b'\x02\x00'*10),(9,b''),
                  (2,b'Hello world'),(3,b'\x03\x00'*10),(9,b''),
                  (4,json.dumps(dict(audio_frames=1,wall_seconds=1.)).encode())])
    class Link:
        def write(self,*args):pass
        def request(self,op,*args):
            if op==22:return b''
            kind,payload=next(packets)
            return struct.pack('<2I',kind,len(payload))+payload
    session=BoardVoiceSession(output_directory=tmp_path,on_event=events.append)
    session.link=Link()
    session.reply(prompt='Hello',stream_audio=True)
    speech=[event for event in events if event['kind']=='speech']
    assert [x['pcm'] for x in speech]==[b'\x01\x00'*10+b'\x02\x00'*10,b'\x03\x00'*10]
    assert [x['text'] for x in speech]==['Hello','Hello world']


def test_synthesis_schedule_preserves_the_stream_flag_and_other_request_fields(tmp_path):
    from tools.zu3eg.board_audio import BoardVoiceSession
    incoming=iter([(4,json.dumps(dict(audio_frames=0,wall_seconds=0.)).encode())])
    payloads=[]
    class Link:
        def write(self,address,data):payloads.append(bytes(data))
        def request(self,op,*args):
            if op==22:return b''
            kind,payload=next(incoming)
            return struct.pack('<2I',kind,len(payload))+payload
    session=BoardVoiceSession(output_directory=tmp_path)
    session.link=Link()
    session.reply(prompt='Hello',stream_audio=True,synthesis_batch_frames=4,synthesis_first_frames=8)
    fields=struct.unpack_from('<8I',payloads[0])
    assert fields[5]==1|(4<<8)|(8<<16)
    assert fields[4]==768 and fields[6]==42
    assert payloads[0][32:]==b'Hello\0'


def test_input_audio_keeps_resampling_and_channel_mixing_on_arm(tmp_path):
    wavfile=pytest.importorskip('scipy.io.wavfile')
    from tools.zu3eg.board_audio import recording_payload
    path=tmp_path/'stereo.wav'
    values=np.array([[.5,-.25],[0.,.125]],dtype='<f4')
    wavfile.write(path,48000,values)
    data,rate,frames,format=recording_payload(path)
    assert (rate,frames,format)==(48000,2,2|(4<<8)|(1<<16))
    np.testing.assert_array_equal(np.frombuffer(data,'<f4').reshape(2,2),values)


def test_audio_sampler_keeps_four_distinct_candidates_when_code_zero_is_best(tmp_path):
    import ctypes
    import subprocess
    from pathlib import Path
    from tools.zu3eg.board_audio_build import function_end
    source=(Path(__file__).parents[1]/'boards/mys-zu3eg/ethernet/audio_board.c').read_text()
    start=source.index('static unsigned sample_code(')
    end=function_end(source,source.index('{',start))
    body=source[start:end].replace('static unsigned sample_code','unsigned sample_code',1)
    code=tmp_path/'sample.c'
    code.write_text('#include <stdint.h>\n#include <math.h>\nstatic uint32_t random_state=42;\n'+body)
    library=tmp_path/'sample.so'
    subprocess.run(['cc','-shared','-fPIC','-O2',str(code),'-lm','-o',str(library)],check=True)
    sampler=ctypes.CDLL(str(library)).sample_code
    sampler.argtypes=[ctypes.c_void_p]
    sampler.restype=ctypes.c_uint
    logits=np.full(2049,-99,dtype='<f4')
    logits[:4]=[4,3.9,3.8,3.7]
    selected={sampler(logits.ctypes.data) for _ in range(1000)}
    assert selected=={0,1,2,3}


def test_microphone_capture_preserves_raw_rate_channels_and_samples(tmp_path):
    wavfile=pytest.importorskip('scipy.io.wavfile')
    from tools.zu3eg.voice_audio import save_raw_recording
    rate=48000
    time=np.arange(rate)/rate
    signal=np.sin(2*np.pi*440*time).astype('<f4')*.2
    captured=np.stack((signal,signal*.5),axis=1)
    path=tmp_path/'microphone.wav'
    duration=save_raw_recording(path,captured.tobytes(),'float32',2,rate)
    saved_rate,saved=wavfile.read(path)
    assert (duration,saved_rate)==(1.,rate)
    np.testing.assert_array_equal(saved,captured)


def test_final_synthesis_flushes_audio_when_all_codec_frames_are_already_decoded(tmp_path):
    import ctypes
    import subprocess
    from pathlib import Path
    from tools.zu3eg.board_audio_build import function_end
    source=(Path(__file__).parents[1]/'boards/mys-zu3eg/ethernet/audio_board.c').read_text()
    start=source.index('static void synthesize(int final)')
    end=function_end(source,source.index('{',start))
    function=source[start:end]
    code=tmp_path/'final_audio.c'
    code.write_text(r'''
#include <stdint.h>
#include <stdlib.h>
#include <math.h>
typedef uint64_t XTime;
typedef struct {double re,im;} Complex;
#define EVENT_BYTES 65536
#define PI 3.14159265358979323846
static unsigned audio_frames=8,synthesized=8,stft_rows=48,pcm_generated=14880,pcm_sent;
static int host_waveform;
static void *synthesis_state;
static uint64_t device_cycles,synthesis_ticks,synthesis_cycles;
static int matrix_callback;
static int64_t codec[8][8];
static double waveform[17000],envelope[17000];
static int16_t pcm_output[17000];
static unsigned published_bytes,phrase_marks;
static void XTime_GetTime(XTime *value){static uint64_t clock;*value=++clock;}
static void *otpu_audio_stream_create(void){abort();}
static int otpu_audio_stream_decode(void*a,void*b,int64_t*c,int d,float*e,int f){abort();}
static void fail_runtime(const char *message){abort();}
static void board_network_poll(void){}
static void fft(const Complex*a,Complex*b,int c,int d,int e){abort();}
static unsigned phrase_end(unsigned start,unsigned end){return start;}
static void publish(unsigned kind,const void *data,unsigned bytes){
    if(kind==3)published_bytes+=bytes;
    if(kind==9)++phrase_marks;
}
''' + function + r'''
int check_final_audio(void) {
    for(unsigned i=0;i<17000;++i){waveform[i]=.01;envelope[i]=1;}
    synthesize(1);
    return published_bytes==48*320*2 && pcm_sent==48*320 && phrase_marks==1;
}
''')
    library=tmp_path/'final_audio.so'
    subprocess.run(['cc','-shared','-fPIC','-O2',str(code),'-lm','-o',str(library)],check=True)
    assert ctypes.CDLL(str(library)).check_final_audio()==1
