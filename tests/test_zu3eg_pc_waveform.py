"""Streaming inverse STFT preserves the native voice across packet boundaries."""
import numpy as np
import pytest

pytest.importorskip('scipy')

from tools.zu3eg.audio_synthesis import reconstruct
from tools.zu3eg.pc_waveform import WaveformReconstructor,_phrase_end,prepare


def test_waveform_path_runs_without_a_compiler_or_custom_shared_library(monkeypatch):
    import ctypes
    import subprocess
    def forbidden(*args,**kwargs):
        pytest.fail('Waveform reconstruction requested a compiler or shared library')
    monkeypatch.setattr(subprocess,'run',forbidden)
    monkeypatch.setattr(ctypes,'CDLL',forbidden)
    prepare()
    renderer=WaveformReconstructor()
    values=np.zeros((12,1282),np.float32)
    values[:,:641]=-7
    renderer.append(0,values[:6])
    renderer.append(6,values[6:])
    renderer.take_phrase()
    renderer.finish(12)
    assert len(renderer.take_phrase(final=True))==12*320*2


def scalar_phrase_reference(pcm,start,end):
    import math
    first_active=end;voiced=quiet_start=0;boundary=start
    windows=range(start,end-479,480)
    maximum=max((math.sqrt(sum(float(x)*float(x) for x in pcm[at:at+480])/480)
                 for at in windows),default=0)
    threshold=min(196.,maximum*.04)
    for at in windows:
        values=pcm[at:at+480]
        rms=math.sqrt(sum(float(x)*float(x) for x in values)/480)
        quiet=rms<=threshold and max(abs(int(x)) for x in values)<=786
        if quiet:
            if not quiet_start:quiet_start=at+1
            left=quiet_start-1
            if at+480-left>=17*480 and left>=first_active+32*480 and voiced>=12:
                boundary=left+(at+480-left)//2
        else:
            if first_active==end:first_active=at
            voiced+=1;quiet_start=0
    return boundary


@pytest.mark.parametrize('start',[0,120,240,480])
def test_python_phrase_rule_matches_previous_pcm_rule_including_offset_windows(start):
    rng=np.random.default_rng(62)
    examples=[np.zeros(100*480,np.int16),np.full(100*480,-32768,np.int16),
              rng.integers(-32768,32768,100*480,dtype=np.int16)]
    levels=[12000]*36+[0]*17+[10000]*14+[0]*21+[100]*24+[0]*22
    examples.append(np.repeat(np.asarray(levels,np.int16),480))
    for samples in examples:
        for end in [start,start+48*480,len(samples)-13,len(samples)]:
            assert _phrase_end(samples,start,end)==scalar_phrase_reference(samples,start,end)


def test_phrase_midpoint_can_fall_halfway_between_level_windows():
    samples=np.repeat(np.array([12000]*36+[0]*17,np.int16),480)
    assert _phrase_end(samples,0,len(samples))==36*480+17*240


@pytest.mark.parametrize('rows,parts', [(1,1),(2,1),(6,1),(48,12),(126,12),(1968,12),(3000,12)])
def test_pc_reconstruction_matches_double_precision_inverse_stft(rows, parts):
    rng = np.random.default_rng(rows)
    features = rng.uniform(-np.pi,np.pi,(rows,1282)).astype(np.float32)
    features[:,:641] = rng.uniform(-7,-1,(rows,641))
    expected = reconstruct(features.astype(np.float64)).astype(np.float64)
    expected_pcm = (np.clip(expected*2,-.98,.98)*32767).astype('<i2')
    renderer = WaveformReconstructor()
    for first in range(0,rows,parts):
        renderer.append(first,features[first:first+parts])
    renderer.finish(rows)
    assert renderer.samples == rows*320
    difference = renderer.pcm[:renderer.samples].astype(np.int32)-expected_pcm.astype(np.int32)
    assert np.max(np.abs(difference)) <= 1


def test_packet_boundaries_do_not_change_reconstruction():
    values = np.random.default_rng(4).normal(size=(120,1282)).astype(np.float32)
    values[:,:641] -= 5
    a,b = WaveformReconstructor(),WaveformReconstructor()
    a.append(0,values)
    a.finish(120)
    for first in range(0,120,12):
        b.append(first,values[first:first+12])
    b.finish(120)
    np.testing.assert_array_equal(a.pcm[:a.samples],b.pcm[:b.samples])
    with pytest.raises(ValueError,match='Invalid'):
        b.append(120,values[:1])


def test_reconstruction_refuses_missing_or_nonfinite_rows():
    renderer = WaveformReconstructor()
    values = np.zeros((12,1282),np.float32)
    with pytest.raises(ValueError):
        renderer.append(12,values)
    values[0,0] = np.nan
    with pytest.raises(ValueError):
        renderer.append(0,values)
    with pytest.raises(ValueError):
        renderer.finish(12)


def test_board_feature_packets_produce_complete_pc_audio(tmp_path):
    import json,struct,wave
    from tools.zu3eg.board_audio import BoardVoiceSession
    values = np.random.default_rng(19).normal(size=(12,1282)).astype('<f4')
    values[:,:641] -= 5
    first = struct.pack('<2I',0,6)+values[:6].tobytes()
    second = struct.pack('<2I',6,6|0x80000000)+values[6:].tobytes()
    result = dict(audio_frames=2,timings=dict(speech_synthesis_seconds=.1))
    packets = iter([(2,b'Hello'),(10,first),(10,second),(11,struct.pack('<I',12)),
                    (4,json.dumps(result).encode())])
    events=[]
    class Link:
        def write(self,address,data):
            assert struct.unpack_from('<8I',data)[7] & (1 << 24)
        def request(self,op,*args):
            if op==22:return b''
            kind,data=next(packets)
            return struct.pack('<2I',kind,len(data))+data
    session=BoardVoiceSession(output_directory=tmp_path,on_event=events.append)
    session.link=Link()
    report=session.reply(prompt='Hello',stream_audio=True)
    assert report['waveform_reconstruction']=='PC'
    assert report['pc_neural_inference'] is False
    assert report['timings']['pc_waveform_reconstruction_seconds']>0
    assert report['output_audio_seconds']==.16
    speech=[e for e in events if e['kind']=='speech']
    assert len(speech)==1 and len(speech[0]['pcm'])==7680
    with wave.open(report['output_audio'],'rb') as output:
        assert output.getnframes()==3840


def test_invalid_board_feature_packet_closes_the_inference_connection(tmp_path):
    import struct
    from tools.zu3eg.board_audio import BoardVoiceSession
    class Link:
        closed=False
        def write(self,*args):pass
        def request(self,op,*args):
            if op==22:return b''
            return struct.pack('<4I',10,8,0,12)
        def close(self):
            self.closed=True
    link=Link()
    session=BoardVoiceSession(output_directory=tmp_path)
    session.link=link
    with pytest.raises(ConnectionError):
        session.reply(prompt='Hello')
    assert link.closed and session.link is None
