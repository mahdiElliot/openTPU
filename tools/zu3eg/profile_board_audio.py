"""Profile a resident board voice turn, including chunk delivery and PL counters."""
import argparse
import json
from pathlib import Path
import time

from .board_audio import BoardVoiceSession, DEFAULT_BOARD_OUT, ensure_board_runtime
from .ethernet import Ethernet
from .pc_waveform import prepare

COUNTERS = ('uptime','running','mxu_busy','mxu_mac','vpu_busy','quantizer_busy',
            'dma_busy','tmem_deny','dram_read','dram_write','dram_wait','instructions','mxu_starve')


def snapshot(link):
    link.write(0x80000050,b'\x01\0\0\0')
    # The standalone transport accepts one aligned word per CSR request.
    words=[int(link.read(0x80000100+4*i,4).view('<u4')[0]) for i in range(len(COUNTERS)*2)]
    return {name:words[2*i]|(words[2*i+1]<<32) for i,name in enumerate(COUNTERS)}


def profile(prompt,out,audio=None,address='172.16.142.169',board_dir=DEFAULT_BOARD_OUT,
            synthesis_batch=0,synthesis_first=0,max_new=768):
    out=Path(out)
    ensure_board_runtime(board_dir,address)
    prepare()
    events=[]
    started=0
    def event(value):
        elapsed=time.perf_counter()-started
        row=dict(seconds=elapsed,kind=value['kind'])
        if value['kind']=='speech':
            row['audio_seconds']=len(value['pcm'])/48000
        elif value['kind']=='text':
            row['characters']=len(value['text'])
        elif value['kind']=='status':
            row['message']=value['message']
            print(value['message'],flush=True)
        events.append(row)
    session=BoardVoiceSession(output_directory=out,on_event=event)
    session.link=Ethernet(address,read_idle_timeout=10)
    try:
        session.clear()
        before=snapshot(session.link)
        started=time.perf_counter()
        report=session.reply(prompt=prompt,audio=audio,max_new=max_new,stream_audio=True,
            synthesis_batch_frames=synthesis_batch,synthesis_first_frames=synthesis_first)
        elapsed=time.perf_counter()-started
        after=snapshot(session.link)
    finally:
        session.close()
    counters={name:(after[name]-before[name])%(1<<64) for name in COUNTERS}
    timings=report['timings']
    chunks=[r for r in events if r['kind']=='speech']
    result=dict(request=dict(prompt=prompt,input_audio=str(audio) if audio else None,
        history='empty',voice_mode='early phrases',model_resident=True),
        client_total_seconds=elapsed,board_total_seconds=report['wall_seconds'],
        latency_seconds=dict(first_text_seconds=next((r['seconds'] for r in events if r['kind']=='text'),None),
            first_audio_chunk_ready_seconds=chunks[0]['seconds'] if chunks else None),
        stage_seconds=dict(audio_preprocessing=timings['audio_preprocessing_seconds'],
            speech_encoder=timings['speech_encoder_seconds'],tokenization=timings['tokenization_seconds'],
            context_and_state=timings['state_setup_seconds'],language_prefill=timings['language_prefill_seconds'],
            language_decode=timings['language_decode_seconds'],audio_code_generation=timings['depthformer_seconds'],
            generation_control=timings['generation_seconds']-timings['language_decode_seconds']-timings['depthformer_seconds'],
            speech_synthesis=timings['speech_synthesis_seconds']),
        pl_counters=counters,
        pl_activity_counters_available=any(counters[name] for name in COUNTERS[2:]),
        events=events,response=report)
    out.mkdir(parents=True,exist_ok=True)
    (out/'profile.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k not in ('events','response')},indent=2),flush=True)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prompt',default='How can artificial intelligence run on a device with limited memory?')
    parser.add_argument('--audio',type=Path)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--address',default='172.16.142.169')
    parser.add_argument('--board-dir',type=Path,default=DEFAULT_BOARD_OUT)
    parser.add_argument('--synthesis-batch',type=int,default=0)
    parser.add_argument('--synthesis-first',type=int,default=0)
    parser.add_argument('--max-new',type=int,default=768)
    args=parser.parse_args()
    profile(args.prompt,args.out,args.audio,args.address,args.board_dir,
            args.synthesis_batch,args.synthesis_first,args.max_new)


if __name__=='__main__':
    main()
