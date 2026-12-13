/* Arm owns the request and model state. Neural programs execute through the PL CSR. */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "xil_cache.h"
#include "xil_io.h"
#include "xtime_l.h"
#include "board_config.h"

#define SHARED 0x10000000U
#define CONTROL 0x80000000U
#define REQUEST 0x7d000000U
#define REQUEST_BYTES (32U << 20)
#define ARRAY_LEN(a) (sizeof(a)/sizeof((a)[0]))
#define PI 3.14159265358979323846
#define MAX_SAMPLES (40 * 24000)
#define QSIZE 64
#define EVENT_BYTES 65536
#define PTR(type, offset) ((type *)((uintptr_t)SHARED + (uintptr_t)(offset)))
static int runtime_error, model_ready, active, in_tick, cancelled;
static uint64_t device_cycles, device_runs;
static uint64_t preprocessing_ticks, tokenizer_ticks, encoder_ticks, encoder_cycles;
static uint64_t prefill_ticks, synthesis_ticks, synthesis_cycles;
static uint64_t state_setup_ticks, prefill_cycles, generation_ticks;
static uint64_t depthformer_ticks, depthformer_cycles;
static char error_text[128];
void board_audio_disconnect(void) { if(active)cancelled=1; }
static struct { uint32_t kind,bytes; uint8_t data[EVENT_BYTES]; } events[QSIZE];
static unsigned event_head, event_tail;
static unsigned char response_buffer[EVENT_BYTES + 16];
static uint32_t response_words[16];
static XTime request_started;
static unsigned synthesis_batch_frames,synthesis_first_frames;

static void fail_runtime(const char *message) {
    if (!runtime_error) snprintf(error_text,sizeof(error_text),"%s",message);
    runtime_error=1;
}
void board_memory_error(void) { fail_runtime("Arm graph scratch allocation failed"); }

static void publish(uint32_t kind,const void *data,uint32_t size) {
    if (size > EVENT_BYTES) { fail_runtime("Output event exceeds its buffer"); return; }
    while (event_tail-event_head==QSIZE && !cancelled) board_network_poll();
    if (cancelled && kind!=5) return;
    if(event_tail-event_head==QSIZE)++event_head;
    unsigned slot=event_tail%QSIZE;
    events[slot].kind=kind; events[slot].bytes=size;
    if (size) memcpy(events[slot].data,data,size);
    ++event_tail;
}

static void status_text(const char *text) { publish(1,text,strlen(text)); }

static BoardProgram loaded_program;
static uint32_t loaded_argument=UINT32_MAX;
static int pl_running;
static XTime pl_started;
static uint64_t program_loads, program_reuses, program_load_ticks, overlapped_batches;

void board_pl_invalidate(void) {
    loaded_program=(BoardProgram){0,0};
    loaded_argument=UINT32_MAX;
}

static int pl_begin(BoardProgram code,uint32_t io_offset) {
    if (runtime_error || cancelled) return -1;
    if(pl_running){fail_runtime("PL scheduling overlap on the same engine");return -1;}
    XTime begin,now;
    XTime_GetTime(&begin);
    Xil_Out32(CONTROL+8,4);
    while (!(Xil_In32(CONTROL+12)&8)) {
        board_network_poll();
        XTime_GetTime(&now);
        if (now-begin>COUNTS_PER_SECOND*5) {fail_runtime("PL did not stop");return -1;}
    }
    if(code.address!=loaded_program.address || code.count!=loaded_program.count) {
        Xil_Out32(CONTROL+16,code.address); Xil_Out32(CONTROL+20,code.count);
        Xil_Out32(CONTROL+8,2);
        while (Xil_In32(CONTROL+12)&4) {
            board_network_poll();
            XTime_GetTime(&now);
            if (now-begin>COUNTS_PER_SECOND*5) {fail_runtime("PL program load timed out");return -1;}
        }
        loaded_program=code;++program_loads;
    } else ++program_reuses;
    if(loaded_argument==UINT32_MAX) {
        for(unsigned k=0;k<7;++k)Xil_Out32(CONTROL+0x60+4*k,0);
    }
    if(loaded_argument!=io_offset)Xil_Out32(CONTROL+0x7c,io_offset);
    loaded_argument=io_offset;
    XTime_GetTime(&now);program_load_ticks+=now-begin;
    pl_started=now;pl_running=1;
    Xil_Out32(CONTROL+8,5);
    return 0;
}

static int pl_wait(void) {
    if(!pl_running)return runtime_error?-1:0;
    XTime now;
    for (;;) {
        uint32_t state=Xil_In32(CONTROL+12);
        if (state&0x112) {fail_runtime("PL execution error");break;}
        if ((state&9)==9) {
            device_cycles+=(uint64_t)Xil_In32(CONTROL+24)|((uint64_t)Xil_In32(CONTROL+28)<<32);
            ++device_runs; Xil_Out32(CONTROL+8,0); pl_running=0;return 0;
        }
        board_network_poll();
        XTime_GetTime(&now);
        if (cancelled || now-pl_started>COUNTS_PER_SECOND*10) {fail_runtime("PL execution timed out");break;}
    }
    Xil_Out32(CONTROL+8,0);pl_running=0;board_pl_invalidate();
    return -1;
}

static int execute_pl(BoardProgram code) {
    return pl_begin(code,0)?-1:pl_wait();
}

static void put_shared(uint32_t address,const void *input,size_t bytes) {
    Xil_DCacheInvalidateRange(SHARED+address,bytes);
    memcpy(PTR(void,address),input,bytes);
    Xil_DCacheFlushRange(SHARED+address,bytes);
}

void board_vector(int index,const float *a,const float *b,float *out,int rows) {
    const BoardVector *v=&vectors[index];
    int outcols=v->reduced?1:v->cols;
    for (int first=0;first<rows;) {
        const BoardBatch *batch=&v->batches[v->count-1];
        while(batch->rows>rows-first)--batch;
        int count=batch->rows;
        if (runtime_error) {memset(out,0,(size_t)rows*outcols*4);return;}
        put_shared(BOARD_INPUT,a+(size_t)first*v->cols,(size_t)count*v->cols*4);
        if (v->mode) {
            int offset=v->mode==3?first:v->mode==4?first*v->cols:0;
            int size=v->mode==1?1:v->mode==2?v->cols:v->mode==3?count:count*v->cols;
            put_shared(BOARD_INPUT+(256<<10),b+offset,(size_t)size*4);
        }
        if (execute_pl(batch->code)) return;
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,(size_t)count*outcols*4);
        memcpy(out+(size_t)first*outcols,PTR(void,BOARD_OUTPUT),(size_t)count*outcols*4);
        first+=count;
    }
}

void board_float_matmul(int index,const float *a,const float *b,float *out,
                        int batches,int m,int k,int n) {
    float *transpose=malloc((size_t)k*n*4);
    if (!transpose) {fail_runtime("Attention scratch allocation failed");return;}
    for (int batch=0;batch<batches;++batch) {
        for (int c=0;c<n;++c)
            for (int j=0;j<k;++j) transpose[c*k+j]=b[batch*k*n+j*n+c];
        put_shared(BOARD_INPUT,a+(size_t)batch*m*k,(size_t)m*k*4);
        put_shared(BOARD_INPUT+(256<<10),transpose,(size_t)n*k*4);
        if (execute_pl(vectors[index].code)) break;
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,(size_t)m*n*4);
        memcpy(out+(size_t)batch*m*n,PTR(void,BOARD_OUTPUT),(size_t)m*n*4);
    }
    free(transpose);
}

static const BoardMatrix *find_matrix(const void *weights) {
    uintptr_t address=(uintptr_t)weights-SHARED;
    for (unsigned i=0;i<ARRAY_LEN(matrices);++i)
        if (matrices[i].source==address) return &matrices[i];
    fail_runtime("A learned projection has no prepared PL matrix");
    return NULL;
}

static void prepare_projection(const float *input,const BoardMatrix *w,int first,int count,int k,unsigned slot) {
        float *scratch=PTR(float,BOARD_INPUT+slot*BOARD_STAGING_STRIDE);
        Xil_DCacheInvalidateRange((uintptr_t)scratch,(size_t)count*w->k*4);
        for(int r=0;r<count;++r) {
            memcpy(scratch+r*w->k,input+(size_t)(first+r)*k,(size_t)k*4);
            if(k<w->k)memset(scratch+r*w->k+k,0,(size_t)(w->k-k)*4);
        }
        Xil_DCacheFlushRange((uintptr_t)scratch,(size_t)count*w->k*4);
}

static void consume_projection(float *out,const BoardMatrix *w,int first,int count,int n,unsigned slot) {
        uint32_t address=BOARD_OUTPUT+slot*BOARD_STAGING_STRIDE;
        Xil_DCacheInvalidateRange(SHARED+address,(size_t)count*w->n*4);
        for(int r=0;r<count;++r)memcpy(out+(size_t)(first+r)*n,PTR(float,address)+r*w->n,(size_t)n*4);
}

static int project_native(float *out,const float *input,const BoardMatrix *w,int rows,int k,int n) {
    if (!w || k>w->k || n>w->n || rows<1) return -1;
    int first=0,count=rows<6?rows:6;
    unsigned slot=0;
    prepare_projection(input,w,first,count,k,slot);
    if(pl_begin(w->programs[count-1],0))return -1;
    while(first+count<rows) {
        int next_first=first+count,next_count=rows-next_first<6?rows-next_first:6;
        unsigned next_slot=1-slot;
        prepare_projection(input,w,next_first,next_count,k,next_slot);
        if(pl_wait())return -1;
        if(pl_begin(w->programs[next_count-1],next_slot*BOARD_STAGING_STRIDE))return -1;
        consume_projection(out,w,first,count,n,slot);
        ++overlapped_batches;
        first=next_first;count=next_count;slot=next_slot;
    }
    if(pl_wait())return -1;
    consume_projection(out,w,first,count,n,slot);
    return 0;
}

static int matrix_callback(float *out,const float *input,const uint8_t *weights,
    const float *scales,const void *zero,const float *bias,int rows,int k,int n,int bits,int block,int zero_format) {
    (void)scales;(void)zero;(void)bits;(void)block;(void)zero_format;
    int rc=project_native(out,input,find_matrix(weights),rows,k,n);
    if (bias && !rc) {
        /* Learned graph nodes carry their own bias operations on the VPU. */
        for(int r=0;r<rows;++r) for(int j=0;j<n;++j) out[r*n+j]+=bias[j];
    }
    return rc;
}

void otpu_audio_nbits(float *out,const float *input,const uint8_t *weights,
    const float *scales,const void *zero,const float *bias,int rows,int k,int n,int bits,int block,int zero_format) {
    if(matrix_callback(out,input,weights,scales,zero,bias,rows,k,n,bits,block,zero_format))
        memset(out,0,(size_t)rows*n*4);
}

void otpu_audio_f32(float *out,const float *in,const float *w,int rows,int k,int n) {
    (void)in;(void)w; memset(out,0,(size_t)rows*n*4);
    (void)k;fail_runtime("Unexpected graph projection");
}
int otpu_audio_detokenizer_enabled(void) {return 0;}
int otpu_audio_detokenizer_limit(int maximum) {return maximum;}

void board_conv(const float *x,const float *w,const float *bias,float *y,
    int channels,int ih,int iw,int outputs,int oh,int ow,int kh,int kw,int sh,int sw,int ph,int pw,int group) {
    int taps=kh*kw;
    if(group==channels && outputs==channels) {
        int primitive=taps==41?BV_DOT_41_COLUMN:taps==9?BV_DOT_9_COLUMN:BV_DOT_3_COLUMN;
        if(taps!=3 && taps!=9 && taps!=41){fail_runtime("Unsupported depthwise convolution");return;}
        int batch=vectors[primitive].rows;
        float patch[4096], values[4096];
        for(int c=0;c<outputs;++c)
            for(int pos=0;pos<oh*ow;pos+=batch) {
                int count=oh*ow-pos<batch?oh*ow-pos:batch;
                for(int r=0;r<count;++r)
                    for(int a=0;a<kh;++a) for(int b=0;b<kw;++b) {
                        int iy=(pos+r)/ow*sh-ph+a, ix=(pos+r)%ow*sw-pw+b;
                        patch[r*taps+a*kw+b]=iy>=0 && iy<ih && ix>=0 && ix<iw?x[((size_t)c*ih+iy)*iw+ix]:0;
                    }
                board_vector(primitive,patch,w+c*taps,values,count);
                if(bias)board_vector(BV_ADD_1_SCALAR,values,bias+c,values,count);
                memcpy(y+(size_t)c*oh*ow+pos,values,(size_t)count*4);
            }
    } else {
        const BoardMatrix *matrix=find_matrix(w);
        int k=channels*taps;
        float *patch=malloc((size_t)6*k*4), *values=malloc((size_t)6*outputs*4);
        if(!patch || !values){free(patch);free(values);fail_runtime("Convolution scratch failed");return;}
        for(int pos=0;pos<oh*ow;pos+=6) {
            int count=oh*ow-pos<6?oh*ow-pos:6;
            for(int r=0;r<count;++r) for(int c=0;c<channels;++c)
                for(int a=0;a<kh;++a) for(int b=0;b<kw;++b) {
                    int iy=(pos+r)/ow*sh-ph+a,ix=(pos+r)%ow*sw-pw+b;
                    patch[r*k+(c*kh+a)*kw+b]=iy>=0 && iy<ih && ix>=0 && ix<iw?x[((size_t)c*ih+iy)*iw+ix]:0;
                }
            project_native(values,patch,matrix,count,k,outputs);
            if(bias)board_vector(BV_ADD_256_COLUMN,values,bias,values,count);
            for(int r=0;r<count;++r)for(int c=0;c<outputs;++c)
                y[(size_t)c*oh*ow+pos+r]=values[r*outputs+c];
        }
        free(patch);free(values);
    }
}

void board_rms(float *out,const float *x,const float *w,int rows,int width,float eps) {
    (void)eps; board_vector(width==512?BV_RMSNORM_512_COLUMN:BV_RMSNORM_32_COLUMN,x,w,out,rows);
}

void board_rotate(float *x,int heads,const float *cosine,const float *sine) {
    put_shared(BOARD_INPUT,x,(size_t)heads*32*4);
    put_shared(BOARD_INPUT+(256<<10),cosine,64);
    put_shared(BOARD_INPUT+(256<<10)+128,sine,64);
    execute_pl(heads==8?rotate8:rotate16);
    Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,(size_t)heads*32*4);
    memcpy(x,PTR(void,BOARD_OUTPUT),(size_t)heads*32*4);
}

void board_short_conv(float *out,const float *p,float previous[2][512],const float *w,int rows,int position) {
    (void)position;
    float taps[3][512];
    for(int t=0;t<3;++t)for(int j=0;j<512;++j)taps[t][j]=w[j*3+t];
    put_shared(BOARD_INPUT+65536,previous,2*512*4);
    put_shared(BOARD_INPUT+131072,taps,sizeof(taps));
    for(int first=0;first<rows;) {
        int remaining=rows-first,index=remaining>=6?3:remaining>=4?2:remaining>=2?1:0;
        int count=(int[]){1,2,4,6}[index];
        put_shared(BOARD_INPUT,p+(size_t)first*1536,(size_t)count*1536*4);
        if(execute_pl(convolution_programs[index]))return;
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,(size_t)count*512*4);
        memcpy(out+(size_t)first*512,PTR(void,BOARD_OUTPUT),(size_t)count*512*4);
        first+=count;
    }
    Xil_DCacheInvalidateRange(SHARED+BOARD_INPUT+65536,2*512*4);
    memcpy(previous,PTR(void,BOARD_INPUT+65536),2*512*4);
}

void board_attention(float *y,float *q,float *k,const float *v,float pk[30][256],float pv[30][256],
    const float *q_gamma,const float *k_gamma,const float *cosine,const float *sine,int rows,int position) {
    float keys[8][30][32],values[8][32][30];
    put_shared(BOARD_INPUT+196608,q_gamma,128);
    put_shared(BOARD_INPUT+196736,k_gamma,128);
    for(int r=0;r<rows;++r) {
        int pos=position+r, first=pos>=30?pos-29:0, count=pos-first+1;
        memcpy(pv[pos%30],v+r*256,256*4);
        for(int h=0;h<8;++h)for(int j=0;j<30;++j)for(int d=0;d<32;++d) {
            keys[h][j][d]=j<count-1?pk[(first+j)%30][h*32+d]:0;
            values[h][d][j]=j<count?pv[(first+j)%30][h*32+d]:0;
        }
        put_shared(BOARD_INPUT,q+r*512,512*4);
        put_shared(BOARD_INPUT+2048,k+r*256,256*4);
        put_shared(BOARD_INPUT+65536,keys,sizeof(keys));
        put_shared(BOARD_INPUT+131072,values,sizeof(values));
        put_shared(BOARD_INPUT+196864,cosine+pos*32,64);
        put_shared(BOARD_INPUT+196992,sine+pos*32,64);
        if(execute_pl(attention_programs[count-1]))return;
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,512*4);
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT+4096,256*4);
        memcpy(y+r*512,PTR(void,BOARD_OUTPUT),512*4);
        memcpy(pk[pos%30],PTR(void,BOARD_OUTPUT+4096),256*4);
    }
}

void board_mlp(float *x,const void *gate_weights,int rows) {
    uintptr_t source=(uintptr_t)gate_weights-SHARED;
    const BoardMLP *mlp=NULL;
    for(unsigned j=0;j<ARRAY_LEN(mlp_programs);++j)
        if(mlp_programs[j].source==source){mlp=&mlp_programs[j];break;}
    if(!mlp){fail_runtime("Speech MLP has no fused PL program");return;}
    for(int first=0;first<rows;) {
        int remaining=rows-first,index=remaining>=6?3:remaining>=4?2:remaining>=2?1:0;
        int count=(int[]){1,2,4,6}[index];
        put_shared(BOARD_INPUT,x+(size_t)first*512,(size_t)count*512*4);
        if(execute_pl(mlp->programs[index]))return;
        Xil_DCacheInvalidateRange(SHARED+BOARD_OUTPUT,(size_t)count*512*4);
        memcpy(x+(size_t)first*512,PTR(void,BOARD_OUTPUT),(size_t)count*512*4);
        first+=count;
    }
}

/* The remaining routines perform audio transforms, byte tokenization, tensor
 * addressing and random sampling on PS. They never send model tensors to the PC. */
typedef struct {double re,im;} Complex;
static void fft(const Complex *input,Complex *out,int n,int stride,int sign) {
    if(n==1){out[0]=input[0];return;}
    int radix=n%2==0?2:5, width=n/radix;
    for(int r=0;r<radix;++r)fft(input+r*stride,out+r*width,width,stride*radix,sign);
    Complex temp[n];
    for(int k=0;k<n;++k) {
        double re=0,im=0;
        for(int r=0;r<radix;++r) {
            double angle=sign*2*PI*r*k/n,c=cos(angle),s=sin(angle);
            Complex x=out[r*width+k%width];
            re+=x.re*c-x.im*s;im+=x.re*s+x.im*c;
        }
        temp[k]=(Complex){re,im};
    }
    memcpy(out,temp,(size_t)n*sizeof(Complex));
}

static double pcm_sample(const uint8_t *pcm,int frame,int channels,int width,int floating) {
    double sum=0;
    for(int c=0;c<channels;++c) {
        const uint8_t *at=pcm+((size_t)frame*channels+c)*width;
        if(floating){float x;memcpy(&x,at,4);sum+=isfinite(x)?x:0;}
        else if(width==1)sum+=((int)at[0]-128)/128.;
        else if(width==2){int16_t x;memcpy(&x,at,2);sum+=x/32768.;}
        else {int32_t x;memcpy(&x,at,4);sum+=x/2147483648.;}
    }
    return sum/channels;
}

static int mel_input(const uint8_t *pcm,int count,int rate,unsigned format) {
    int channels=format&255,width=(format>>8)&255,floating=(format>>16)&1;
    int samples=(int)((int64_t)count*16000/rate),frames=samples/160;
    if(samples<320 || frames>512){fail_runtime("Input audio exceeds five seconds");return 0;}
    float *speech=malloc((size_t)samples*4), *emphasized=malloc((size_t)samples*4);
    if(!speech || !emphasized){free(speech);free(emphasized);fail_runtime("Audio scratch failed");return 0;}
    for(int t=0;t<samples;++t) {
        double source=(double)t*rate/16000;int at=(int)source;
        double f=source-at;
        speech[t]=(1-f)*pcm_sample(pcm,at,channels,width,floating)+
                  f*pcm_sample(pcm,at+1<count?at+1:at,channels,width,floating);
        emphasized[t]=speech[t]-(t?.97f*speech[t-1]:0);
    }
    Complex input[512],spectrum[512];
    float *filters=PTR(float,BOARD_MEL_FILTERS);
    memset(tensor_speech__body__mel_spectrogram,0,sizeof(tensor_speech__body__mel_spectrogram));
    int total=frames+1<=512?frames+1:512;
    for(int frame=0;frame<total;++frame) {
        for(int j=0;j<512;++j) {
            int at=frame*160+j-256;
            double value=(j>=56 && j<456 && at>=0 && at<samples)?
                emphasized[at]*(.5-.5*cos(2*PI*(j-56)/399)):0;
            input[j]=(Complex){value,0};
        }
        fft(input,spectrum,512,1,-1);
        for(int m=0;m<128;++m) {
            double sum=pow(2.,-24);
            for(int j=0;j<257;++j)sum+=filters[m*257+j]*(spectrum[j].re*spectrum[j].re+spectrum[j].im*spectrum[j].im);
            tensor_speech__body__mel_spectrogram[0][frame][m]=log(sum);
        }
        board_network_poll();
    }
    for(int m=0;m<128;++m) {
        double mean=0,var=0;
        for(int f=0;f<frames;++f)mean+=tensor_speech__body__mel_spectrogram[0][f][m];
        mean/=frames;
        for(int f=0;f<frames;++f){double d=tensor_speech__body__mel_spectrogram[0][f][m]-mean;var+=d*d;}
        double std=sqrt(var/(frames-1))+1e-5;
        for(int f=0;f<frames;++f)tensor_speech__body__mel_spectrogram[0][f][m]=(tensor_speech__body__mel_spectrogram[0][f][m]-mean)/std;
        for(int f=frames;f<512;++f)tensor_speech__body__mel_spectrogram[0][f][m]=0;
    }
    tensor_speech__body__mel_lengths[0]=total;
    free(speech);free(emphasized);return total;
}

static int category(uint32_t cp) {
    uint32_t (*ranges)[3]=(uint32_t (*)[3])(uintptr_t)(SHARED+BOARD_TOKEN_CATEGORIES);
    int low=0,high=BOARD_TOKEN_CATEGORY_COUNT;
    while(low<high){int m=(low+high)/2;if(ranges[m][1]<cp)low=m+1;else high=m;}
    return low<BOARD_TOKEN_CATEGORY_COUNT && ranges[low][0]<=cp?ranges[low][2]:0;
}

static uint32_t character(const unsigned char *text,int *bytes) {
    uint32_t c=text[0];*bytes=1;
    if(c>=0xf0){*bytes=4;c&=7;}else if(c>=0xe0){*bytes=3;c&=15;}else if(c>=0xc0){*bytes=2;c&=31;}
    for(int j=1;j<*bytes;++j){if((text[j]&192)!=128){*bytes=1;return text[0];}c=(c<<6)|(text[j]&63);}
    return c;
}

static int bpe_piece(const unsigned char *text,int bytes,uint32_t *ids,int limit) {
    if(bytes>8192 || bytes>limit)return -1;
    uint32_t *alphabet=PTR(uint32_t,BOARD_TOKEN_BYTES);
    uint32_t (*merge)[4]=(uint32_t (*)[4])(uintptr_t)(SHARED+BOARD_TOKEN_MERGES);
    for(int i=0;i<bytes;++i)ids[i]=alphabet[text[i]];
    int count=bytes;
    while(count>1) {
        uint32_t rank=0xffffffff,token=0;int best=-1;
        for(int i=0;i<count-1;++i) {
            uint32_t h=((ids[i]*0x9e3779b1U)^(ids[i+1]*0x85ebca6bU))&((1<<18)-1);
            while(merge[h][0]!=0xffffffff) {
                if(merge[h][0]==ids[i] && merge[h][1]==ids[i+1]) {
                    if(merge[h][3]<rank){rank=merge[h][3];token=merge[h][2];best=i;}break;
                }
                h=(h+1)&((1<<18)-1);
            }
        }
        if(best<0)break;
        ids[best]=token;memmove(ids+best+1,ids+best+2,(size_t)(count-best-2)*4);--count;
    }
    return count;
}

static int tokenize_impl(const char *value,uint32_t *ids,int limit) {
    const unsigned char *text=(const unsigned char*)value;
    int count=0;
    while(*text) {
        int len;uint32_t cp=character(text,&len);int cat=category(cp),end=len;
        /* GPT byte BPE pieces, including contractions and three-digit groups. */
        if(cp=='\'' && text[1]) {
            const char *tails[]={"s","t","re","ve","m","ll","d"};int found=0;
            for(unsigned j=0;j<ARRAY_LEN(tails);++j) {
                int n=strlen(tails[j]),same=1;
                for(int k=0;k<n;++k)if((text[1+k]|32)!=tails[j][k])same=0;
                if(same){end=1+n;found=1;break;}
            }
            if(found)goto piece;
        }
        if(cat==1 || (cp!='\r' && cp!='\n' && cat!=2 && text[len] &&
                      category(character(text+len,&end))==1)) {
            end=cat==1?0:len;
            while(text[end]){int n;uint32_t c=character(text+end,&n);if(category(c)!=1)break;end+=n;}
        } else if(cat==2) {
            int digits=0;end=0;
            while(text[end] && digits<3){int n;uint32_t c=character(text+end,&n);if(category(c)!=2)break;end+=n;++digits;}
        } else if(cat!=3 || (cp==' ' && text[1] && category(character(text+1,&end))==0)) {
            end=cp==' '?1:0;
            while(text[end]){int n;uint32_t c=character(text+end,&n);if(category(c)!=0)break;end+=n;}
            while(text[end]=='\r'||text[end]=='\n')++end;
        } else {
            end=0;int newline=0;
            while(text[end]){int n;uint32_t c=character(text+end,&n);if(category(c)!=3)break;end+=n;if(c=='\r'||c=='\n')newline=end;}
            if(newline)end=newline;
            else if(text[end] && end>1)--end;
        }
piece:
        if(end<1)end=len;
        int n=bpe_piece(text,end,ids+count,limit-count);
        if(n<0)return -1;
        count+=n;text+=end;
    }
    return count;
}

static int tokenize(const char *value,uint32_t *ids,int limit) {
    XTime begin,end;
    XTime_GetTime(&begin);
    int count=tokenize_impl(value,ids,limit);
    XTime_GetTime(&end);
    tokenizer_ticks+=end-begin;
    return count;
}

static UnunionizedTensors weights;
static unsigned language_position,reply_steps,audio_frames,audio_limit,generated,modality,remaining,text_done;
static unsigned decode_steps;
static uint64_t decode_cycles,decode_ticks;
static uint32_t random_state,history_ids[BOARD_CAPACITY],prompt_ids[BOARD_CAPACITY];
static unsigned history_length,prompt_length,prompt_at,current_reply_length,finish_reason;
static unsigned history_feature_count,turn_count,turn_ends[64],turn_features[64];
static unsigned prompt_prefix,dropped_turns;
static uint32_t current_reply[BOARD_CAPACITY];
static float *history_features;
static int stream_audio,phase;
static int host_waveform;
static int recognizing;
static unsigned recognized_tokens;
static char transcript[4096];
static size_t transcript_bytes;
static char reply_text[16384];
static size_t reply_bytes;
static int64_t codec[BOARD_CODEC_FRAMES][8];
static float embedding[2048];
static float audio_features[512][2048];
static unsigned feature_count,feature_at,synthesized,pcm_sent,pcm_generated;
static void *synthesis_state;
static double waveform[MAX_SAMPLES+1280],envelope[MAX_SAMPLES+1280];
static unsigned stft_rows;
static int16_t pcm_output[MAX_SAMPLES];

static void reset_language(void) {
    for(unsigned r=0;r<ARRAY_LEN(state_regions);++r) {
        memset(PTR(void,state_regions[r][0]),0,state_regions[r][1]);
        Xil_DCacheFlushRange(SHARED+state_regions[r][0],state_regions[r][1]);
    }
    language_position=0;
}

static void embed_token(unsigned token,float *out) {
    const uint8_t *q=weights.tensor_embedding__body__embed_tokens_weight_quant+(size_t)token*2048;
    const uint8_t *zero=weights.tensor_embedding__body__embed_tokens_weight_zp+(size_t)token*64;
    const float *scales=weights.tensor_embedding__body__embed_tokens_weight_scales+(size_t)token*64;
    for(int j=0;j<2048;++j)out[j]=(q[j]-zero[j/32])*scales[j/32];
}

static void decode_rows(const float *input,int rows,int head) {
    if(language_position+rows>BOARD_CAPACITY){fail_runtime("Language context is full");return;}
    XTime begin,end;XTime_GetTime(&begin);
    uint64_t before=device_cycles;
    put_shared(BOARD_LANGUAGE_IO_X,input,(size_t)rows*2048*4);
    for(int r=0;r<rows;++r) {
        float *rope=PTR(float,BOARD_ROPE)+(language_position+r)*64;
        put_shared(BOARD_LANGUAGE_IO_COS+r*128,rope,128);
        put_shared(BOARD_LANGUAGE_IO_SIN+r*128,rope+32,128);
    }
    BoardProgram combined=rows==4?prefill_head_programs[language_position/4]:decoder_head_programs[language_position];
    execute_pl(head && combined.count?combined:
        rows==4?prefill_programs[language_position/4]:decoder_programs[language_position]);
    language_position+=rows;
    if(head) {
        if(!combined.count)execute_pl(head_program);
        Xil_DCacheInvalidateRange(SHARED+BOARD_LANGUAGE_LOGITS,65536*4);
    }
    if(phase==2) {
        XTime_GetTime(&end);
        decode_steps+=rows;decode_cycles+=device_cycles-before;decode_ticks+=end-begin;
    }
}

static unsigned argmax(const float *x,int n) {
    unsigned best=0;for(int j=1;j<n;++j)if(x[j]>x[best])best=j;return best;
}

static unsigned sample_code(const float *logits) {
    unsigned top[4]={UINT32_MAX,UINT32_MAX,UINT32_MAX,UINT32_MAX};
    for(unsigned i=0;i<2049;++i) {
        for(int k=0;k<4;++k)if(top[k]==UINT32_MAX || logits[i]>logits[top[k]]) {
            for(int j=3;j>k;--j)top[j]=top[j-1];
            top[k]=i;
            break;
        }
    }
    double scores[4],sum=0;
    for(int j=0;j<4;++j){scores[j]=exp((double)logits[top[j]]-logits[top[0]]);sum+=scores[j];}
    random_state^=random_state<<13;random_state^=random_state>>17;random_state^=random_state<<5;
    double pick=(random_state+.5)/4294967296.0*sum;
    for(int j=0;j<3;++j){pick-=scores[j];if(pick<=0)return top[j];}
    return top[3];
}

static int depth_frame(int64_t *codes) {
    execute_pl(depth_projection);
    for(unsigned book=0;book<8;++book) {
        uint32_t offset=book?(uint32_t)codes[book-1]*4096:0;
        if(pl_begin(depth_programs[book],offset) || pl_wait())return 1;
        Xil_DCacheInvalidateRange(SHARED+BOARD_DEPTH_LOGITS,2049*4);
        codes[book]=sample_code(PTR(float,BOARD_DEPTH_LOGITS));
    }
    return codes[0]==2048;
}

static void audio_embed(const int64_t *codes) {
    for(int book=0;book<8;++book) tensor_audio_embedding__body__audio_codes[0][book]=book*2049+codes[book];
    graph_stage(4);
    memset(embedding,0,sizeof(embedding));
    for(int b=0;b<8;++b)
        board_vector(BV_ADD_512_FULL,embedding,tensor_audio_embedding__body__audio_embeds[0][b],embedding,4);
}

static unsigned phrase_end(unsigned start,unsigned end) {
    unsigned first_active=end,voiced=0,quiet_start=0,boundary=start;
    double maximum=0;
    for(unsigned at=start;at+480<=end;at+=480) {
        double sum=0;
        for(unsigned j=0;j<480;++j){double x=pcm_output[at+j];sum+=x*x;}
        double rms=sqrt(sum/480);
        if(rms>maximum)maximum=rms;
    }
    double threshold=fmin(196.,maximum*.04);
    for(unsigned at=start;at+480<=end;at+=480) {
        double sum=0;int peak=0;
        for(unsigned j=0;j<480;++j) {
            int x=pcm_output[at+j],a=x<0?-x:x;
            sum+=(double)x*x;if(a>peak)peak=a;
        }
        int quiet=sqrt(sum/480)<=threshold && peak<=786;
        if(quiet) {
            if(!quiet_start)quiet_start=at+1;
            unsigned left=quiet_start-1;
            if(at+480-left>=17*480 && left>=first_active+32*480 && voiced>=12)
                boundary=left+(at+480-left)/2;
        } else {
            if(first_active==end)first_active=at;
            ++voiced;quiet_start=0;
        }
    }
    return boundary;
}

static void synthesize(int final) {
    int count=audio_frames-synthesized;
    if(!count && !final)return;
    XTime begin,end;
    XTime_GetTime(&begin);
    uint64_t before=device_cycles;
    if(count) {
    if(!synthesis_state)synthesis_state=otpu_audio_stream_create();
    float *features=malloc((size_t)count*6*1282*4);
    if(!features || !synthesis_state){free(features);fail_runtime("Speech synthesis allocation failed");return;}
    if(otpu_audio_stream_decode(synthesis_state,NULL,&codec[synthesized][0],count,features,matrix_callback)) {
        fail_runtime("PL speech synthesis failed");free(features);return;
    }
    if(host_waveform) {
        uint32_t packet[2+12*1282];
        unsigned rows=count*6;
        for(unsigned first=0;first<rows;first+=12) {
            unsigned chunk=rows-first<12?rows-first:12;
            packet[0]=stft_rows+first;
            packet[1]=chunk | (first+chunk==rows?0x80000000U:0);
            memcpy(packet+2,features+(size_t)first*1282,(size_t)chunk*1282*4);
            publish(10,packet,8+chunk*1282*4);
            board_network_poll();
        }
        stft_rows+=rows;
    } else {
    Complex spectrum[1280],window[1280];
    for(int r=0;r<count*6;++r) {
        const float *f=features+r*1282;
        for(int j=0;j<641;++j) {
            double magnitude=exp(f[j]),angle=f[641+j];
            spectrum[j]=(Complex){magnitude*cos(angle),magnitude*sin(angle)};
            if(j && j<640)spectrum[1280-j]=(Complex){spectrum[j].re,-spectrum[j].im};
        }
        fft(spectrum,window,1280,1,1);
        for(int j=0;j<1280;++j) {
            double hann=.5-.5*cos(2*PI*j/1280);
            size_t at=(size_t)stft_rows*320+j;
            waveform[at]+=window[j].re/1280*hann;envelope[at]+=hann*hann;
        }
        ++stft_rows;
        board_network_poll();
    }
    }
    synthesized=audio_frames;
    free(features);
    }
    if(host_waveform) {
        if(final)publish(11,&stft_rows,sizeof(stft_rows));
        XTime_GetTime(&end);
        synthesis_ticks+=end-begin;
        synthesis_cycles+=device_cycles-before;
        return;
    }
    unsigned samples=stft_rows*320;
    if(!final && samples>=480)samples-=480;
    for(unsigned i=pcm_generated;i<samples;++i) {
        double value=waveform[i+480]/fmax(envelope[i+480],1e-12)*2;
        pcm_output[i]=(int16_t)(fmax(-.98,fmin(.98,value))*32767);
    }
    pcm_generated=samples;
    unsigned release=final?samples:phrase_end(pcm_sent,samples);
    int emitted=release>pcm_sent;
    while(pcm_sent<release) {
        unsigned n=release-pcm_sent;if(n>EVENT_BYTES/2)n=EVENT_BYTES/2;
        publish(3,pcm_output+pcm_sent,n*2);pcm_sent+=n;
    }
    if(emitted)publish(9,NULL,0);
    XTime_GetTime(&end);
    synthesis_ticks+=end-begin;
    synthesis_cycles+=device_cycles-before;
}

static int add_text(const char *s) {
    int n=tokenize(s,prompt_ids+prompt_length,BOARD_CAPACITY-prompt_length);
    if(n<0){fail_runtime("Input text is too long");return -1;}
    prompt_length+=n;return 0;
}

static void start_prompt(const char *text) {
    prompt_length=0;
    prompt_ids[prompt_length++]=1;
    prompt_ids[prompt_length++]=6;add_text("system\nRespond with interleaved text and audio.");
    prompt_ids[prompt_length++]=7;add_text("\n");
    prompt_prefix=prompt_length;
    prompt_ids[prompt_length++]=6;add_text("user\n");
    for(unsigned j=0;j<feature_count;++j)prompt_ids[prompt_length++]=133;
    add_text(text);
    prompt_ids[prompt_length++]=7;add_text("\n");
    prompt_ids[prompt_length++]=6;add_text("assistant\n");
    dropped_turns=0;
    while(turn_count && prompt_length+history_length+reply_steps>BOARD_CAPACITY) {
        unsigned tokens=turn_ends[0],features=turn_features[0];
        history_length-=tokens;history_feature_count-=features;
        memmove(history_ids,history_ids+tokens,(size_t)history_length*4);
        memmove(history_features,history_features+(size_t)features*2048,(size_t)history_feature_count*8192);
        for(unsigned i=1;i<turn_count;++i) {
            turn_ends[i-1]=turn_ends[i]-tokens;
            turn_features[i-1]=turn_features[i]-features;
        }
        --turn_count;++dropped_turns;
    }
    if(prompt_length+history_length+reply_steps>BOARD_CAPACITY || history_feature_count+feature_count>512) {
        fail_runtime("Question exceeds reserved context");return;
    }
    memmove(prompt_ids+prompt_prefix+history_length,prompt_ids+prompt_prefix,(size_t)(prompt_length-prompt_prefix)*4);
    memcpy(prompt_ids+prompt_prefix,history_ids,(size_t)history_length*4);
    prompt_length+=history_length;
    memmove(audio_features+history_feature_count,audio_features,(size_t)feature_count*8192);
    memcpy(audio_features,history_features,(size_t)history_feature_count*8192);
    feature_count+=history_feature_count;
    char context[128];
    snprintf(context,sizeof(context),"{\"prompt_tokens\":%u,\"capacity\":%u,\"dropped_pairs\":%u}",
        prompt_length,BOARD_CAPACITY,dropped_turns);
    publish(6,context,strlen(context));
    prompt_at=feature_at=0;reset_language();
}

static void start_recognition(void) {
    prompt_length=0;prompt_ids[prompt_length++]=1;
    prompt_ids[prompt_length++]=6;add_text("system\nPerform ASR.");
    prompt_ids[prompt_length++]=7;add_text("\n");
    prompt_ids[prompt_length++]=6;add_text("user\n");
    for(unsigned i=0;i<feature_count;++i)prompt_ids[prompt_length++]=133;
    prompt_ids[prompt_length++]=7;add_text("\n");
    prompt_ids[prompt_length++]=6;add_text("assistant\n");
    prompt_at=feature_at=recognized_tokens=0;
    transcript_bytes=0;transcript[0]=0;
    reset_language();
}

static void prepare_prompt(const char *text,int recognize) {
    XTime begin,end;
    XTime_GetTime(&begin);
    uint64_t before=tokenizer_ticks;
    if(recognize)start_recognition();
    else start_prompt(text);
    XTime_GetTime(&end);
    state_setup_ticks+=end-begin-(tokenizer_ticks-before);
}

int board_audio_command(uint32_t op,uint32_t address,uint32_t bytes,void **response,uint32_t *size) {
    *response=response_words;*size=0;
    if(op==26) {
        if(active || !model_ready || address!=REQUEST || !bytes || bytes>8192)return 1;
        Xil_DCacheInvalidateRange(address,bytes);
        const char *s=(const char*)(uintptr_t)address;
        if(s[bytes-1])return 1;
        int count=tokenize(s,(uint32_t*)response_buffer,EVENT_BYTES/4);
        if(count<0)return 1;
        *response=response_buffer;*size=count*4;return 0;
    }
    if(op==24){
        response_words[0]=BOARD_IMAGE_BYTES;response_words[1]=model_ready;
        response_words[2]=BOARD_FIRMWARE_ID;*size=12;return 0;
    }
    if(op==25){if(active)return 1;history_length=history_feature_count=turn_count=0;return 0;}
    if(op==20) {
        if(active)return 1;
        if(address!=BOARD_IMAGE_BYTES){return 1;}
        size_t sizes[NUM_PARAMETER_TENSORS];
        fill_in_parameter_sizes(sizes);malloc_and_point_parameters(&weights,NULL,sizes);
        if(!history_features)history_features=malloc(512U*8192U);
        if(!history_features)return 1;
        model_ready=1;response_words[0]=1;response_words[1]=BOARD_CAPACITY;
        response_words[2]=BOARD_CODEC_FRAMES;*size=12;return 0;
    }
    if(op==21) {
        uint32_t *head=(uint32_t*)response_buffer;
        head[0]=0;head[1]=0;
        if(event_head<event_tail) {
            unsigned slot=event_head++%QSIZE;
            head[0]=events[slot].kind;head[1]=events[slot].bytes;
            memcpy(response_buffer+8,events[slot].data,head[1]);
        }
        *response=response_buffer;*size=8+head[1];return 0;
    }
    if(op==23) {cancelled=1;return 0;}
    if(op!=22 || active || !model_ready || address!=REQUEST || bytes<32 || bytes>REQUEST_BYTES)return 1;
    Xil_DCacheInvalidateRange(address,bytes);
    const uint32_t *r=(const uint32_t*)(uintptr_t)address;
    unsigned ns=r[2],text_bytes=r[3];
    unsigned channels=r[7]&255,width=(r[7]>>8)&255,floating=(r[7]>>16)&1;
    if(r[0]!=0x4c464d31 || !r[1] || r[1]>192000 || ns>192000*5U ||
       !channels || channels>8 || (width!=1 && width!=2 && width!=4) || (floating && width!=4) ||
       text_bytes>8191 || 32ULL+text_bytes+(uint64_t)width*channels*ns!=bytes || r[4]<1 || r[4]>768)return 1;
    const char *text=(const char*)(r+8);
    if(text_bytes && text[text_bytes-1]!=0)return 1;
    XTime_GetTime(&request_started);
    cancelled=runtime_error=0;error_text[0]=0;event_head=event_tail=0;
    audio_frames=generated=modality=text_done=synthesized=pcm_sent=pcm_generated=stft_rows=current_reply_length=0;
    finish_reason=1;
    reply_bytes=0;reply_text[0]=0;remaining=6;
    reply_steps=r[4];stream_audio=r[5]&1U;random_state=r[6]?r[6]:42;audio_limit=BOARD_CODEC_FRAMES;
    synthesis_batch_frames=(r[5]>>8)&255U;
    synthesis_first_frames=(r[5]>>16)&255U;
    if(!synthesis_batch_frames)synthesis_batch_frames=1;
    if(!synthesis_first_frames)synthesis_first_frames=4;
    host_waveform=(r[7]>>24)&1U;
    device_cycles=device_runs=0;
    program_loads=program_reuses=program_load_ticks=overlapped_batches=0;
    decode_steps=0;decode_cycles=decode_ticks=0;
    preprocessing_ticks=tokenizer_ticks=encoder_ticks=encoder_cycles=0;
    prefill_ticks=synthesis_ticks=synthesis_cycles=0;
    prefill_cycles=generation_ticks=depthformer_ticks=depthformer_cycles=0;
    if(!host_waveform) {
        memset(waveform,0,sizeof(waveform));
        memset(envelope,0,sizeof(envelope));
    }
    if(synthesis_state){otpu_audio_stream_destroy(synthesis_state);synthesis_state=NULL;}
    feature_count=0;phase=0;active=1;
    recognizing=ns && ns<r[1]*3U;
    XTime initialized;XTime_GetTime(&initialized);
    state_setup_ticks=initialized-request_started;
    return 0;
}

void board_audio_tick(void) {
    if(!active || in_tick)return;
    in_tick=1;
    const uint32_t *request=(const uint32_t*)(uintptr_t)REQUEST;
    const char *text=(const char*)(request+8);
    if(phase==0) {
        if(request[2]) {
            status_text("Encoding speech on the board");
            XTime begin,end;
            XTime_GetTime(&begin);
            int mel_frames=mel_input((const uint8_t*)(text+request[3]),request[2],request[1],request[7]);
            XTime_GetTime(&end);
            preprocessing_ticks+=end-begin;
            if(mel_frames) {
                XTime_GetTime(&begin);
                uint64_t before=device_cycles;
                graph_stage(0);
                XTime_GetTime(&end);
                encoder_ticks+=end-begin;
                encoder_cycles+=device_cycles-before;
                feature_count=tensor_speech__body__audio_lengths[0];
                if(feature_count>64)fail_runtime("Speech encoder length is invalid");
                else memcpy(audio_features,tensor_speech__body__audio_embeddings,(size_t)feature_count*2048*4);
            }
        }
        prepare_prompt(text,recognizing);
        status_text(recognizing?"Recognizing speech on the board":"Reading the conversation on the board");
        phase=1;
    } else if(phase==1) {
        XTime begin,end;
        XTime_GetTime(&begin);
        uint64_t before=device_cycles;
        float rows[4][2048];
        int count=prompt_length-prompt_at>=4?4:1;
        for(int r=0;r<count;++r) {
            unsigned token=prompt_ids[prompt_at+r];
            if(token==133 && feature_at<feature_count)memcpy(rows[r],audio_features[feature_at++],8192);
            else embed_token(token,rows[r]);
        }
        decode_rows(&rows[0][0],count,prompt_at+count==prompt_length);
        prompt_at+=count;
        if(prompt_at==prompt_length){
            phase=recognizing?4:2;
            if(!recognizing)status_text("Generating on the board");
        }
        XTime_GetTime(&end);
        prefill_ticks+=end-begin;
        prefill_cycles+=device_cycles-before;
    } else if(phase==4) {
        unsigned token=argmax(PTR(float,BOARD_LANGUAGE_LOGITS),65536);
        if(token==7 || token==130 || recognized_tokens++==64) {
            char combined[8192];
            snprintf(combined,sizeof(combined),"%s%s%s",transcript,text[0]?"\n":"",text);
            publish(7,transcript,transcript_bytes);
            recognizing=0;
            prepare_prompt(combined,0);phase=1;
            status_text("Reading the conversation on the board");
        } else {
            uint32_t offset=PTR(uint32_t,BOARD_TOKEN_OFFSETS)[token];
            unsigned n=PTR(uint16_t,BOARD_TOKEN_LENGTHS)[token];
            if(transcript_bytes+n<sizeof(transcript)) {
                memcpy(transcript+transcript_bytes,PTR(char,BOARD_TOKEN_RAW)+offset,n);
                transcript_bytes+=n;transcript[transcript_bytes]=0;
            }
            embed_token(token,embedding);
            decode_rows(embedding,1,1);
        }
    } else if(phase==2) {
        XTime begin,end;
        XTime_GetTime(&begin);
        uint64_t synthesis_before=synthesis_ticks;
        if(modality==0) {
            unsigned token=argmax(PTR(float,BOARD_LANGUAGE_LOGITS),65536);
            if(token==7){phase=3;finish_reason=0;}
            else {
                if(current_reply_length<BOARD_CAPACITY && token!=130 && token!=128)current_reply[current_reply_length++]=token;
                uint32_t *offsets=PTR(uint32_t,BOARD_TOKEN_OFFSETS);uint16_t *lengths=PTR(uint16_t,BOARD_TOKEN_LENGTHS);
                unsigned n=lengths[token];
                if(reply_bytes+n<sizeof(reply_text)) {
                    memcpy(reply_text+reply_bytes,PTR(char,BOARD_TOKEN_RAW)+offsets[token],n);
                    reply_bytes+=n;reply_text[reply_bytes]=0;
                    if(n)publish(2,reply_text,reply_bytes);
                }
                embed_token(token,embedding);
                if(token==130)text_done=1;
                if(--remaining==0 || text_done){modality=1;remaining=12;}
            }
        } else {
            XTime depth_begin,depth_end;
            XTime_GetTime(&depth_begin);
            uint64_t before=device_cycles;
            int64_t codes[8];int ending=depth_frame(codes);
            XTime_GetTime(&depth_end);
            depthformer_ticks+=depth_end-depth_begin;
            depthformer_cycles+=device_cycles-before;
            if(ending){for(int b=0;b<8;++b)codes[b]=2048;modality=0;}
            else {
                for(int b=0;b<8;++b)codec[audio_frames][b]=codes[b]<2048?codes[b]:2047;
                ++audio_frames;
                if(stream_audio && audio_frames-synthesized>=synthesis_batch_frames && audio_frames>=synthesis_first_frames)synthesize(0);
                if(audio_frames==audio_limit){phase=3;finish_reason=2;}
            }
            if(--remaining==0 && !text_done){modality=0;remaining=6;}
            audio_embed(codes);
        }
        if(++generated>=reply_steps)phase=3;
        if(language_position==BOARD_CAPACITY){phase=3;finish_reason=3;}
        if(phase==2)decode_rows(embedding,1,modality==0);
        XTime_GetTime(&end);
        generation_ticks+=end-begin-(synthesis_ticks-synthesis_before);
    } else if(phase==3) {
        status_text("Preparing the voice on the board");
        synthesize(1);
        if(runtime_error || cancelled)goto finish_tick;
        uint16_t codes[BOARD_CODEC_FRAMES][8];
        for(unsigned i=0;i<audio_frames;++i)for(int b=0;b<8;++b)codes[i][b]=codec[i][b];
        publish(8,codes,audio_frames*16);
        XTime now;XTime_GetTime(&now);
        char result[3072];
        snprintf(result,sizeof(result),
            "{\"complete\":true,\"audio_frames\":%u,\"context_used\":%u,\"context_capacity\":%u,"
            "\"audio_capacity_frames\":%u,\"wall_seconds\":%.3f,\"device_cycles\":%llu,\"device_runs\":%llu,"
            "\"execution\":\"FPGA PL and Arm PS\",\"pc_inference\":%s,\"pc_neural_inference\":false,"
            "\"waveform_reconstruction\":\"%s\","
            "\"scheduling\":{\"program_loads\":%llu,\"program_reuses\":%llu,"
            "\"program_load_seconds\":%.6f,\"overlapped_matrix_batches\":%llu},"
            "\"synthesis_schedule\":{\"batch_frames\":%u,\"first_frames\":%u},"
            "\"turn_complete\":%s,\"stop_reason\":\"%s\","
            "\"language_decode\":{\"steps\":%u,\"cycles\":%llu,\"device_tokens_per_second\":%.3f,"
            "\"wall_tokens_per_second\":%.3f},"
            "\"timings\":{\"audio_preprocessing_seconds\":%.6f,\"tokenization_seconds\":%.6f,"
            "\"speech_encoder_seconds\":%.6f,\"speech_encoder_pl_seconds\":%.6f,"
            "\"language_prefill_seconds\":%.6f,\"speech_synthesis_seconds\":%.6f,"
            "\"speech_synthesis_pl_seconds\":%.6f,\"state_setup_seconds\":%.6f,"
            "\"language_prefill_pl_seconds\":%.6f,\"generation_seconds\":%.6f,"
            "\"language_decode_seconds\":%.6f,\"depthformer_seconds\":%.6f,"
            "\"depthformer_pl_seconds\":%.6f}}",
            audio_frames,language_position,BOARD_CAPACITY,BOARD_CODEC_FRAMES,
            (double)(now-request_started)/COUNTS_PER_SECOND,(unsigned long long)device_cycles,(unsigned long long)device_runs,
            host_waveform?"true":"false",host_waveform?"PC":"Arm",
            (unsigned long long)program_loads,(unsigned long long)program_reuses,
            (double)program_load_ticks/COUNTS_PER_SECOND,(unsigned long long)overlapped_batches,
            synthesis_batch_frames,synthesis_first_frames,
            finish_reason==0?"true":"false",
            finish_reason==0?"end_of_turn":finish_reason==1?"max_new":finish_reason==2?"audio_capacity":"context_capacity",
            decode_steps,(unsigned long long)decode_cycles,
            decode_cycles?decode_steps*200000000./decode_cycles:0.,
            decode_ticks?decode_steps*(double)COUNTS_PER_SECOND/decode_ticks:0.,
            (double)preprocessing_ticks/COUNTS_PER_SECOND,(double)tokenizer_ticks/COUNTS_PER_SECOND,
            (double)encoder_ticks/COUNTS_PER_SECOND,encoder_cycles/200000000.,
            (double)prefill_ticks/COUNTS_PER_SECOND,(double)synthesis_ticks/COUNTS_PER_SECOND,
            synthesis_cycles/200000000.,(double)state_setup_ticks/COUNTS_PER_SECOND,
            prefill_cycles/200000000.,(double)generation_ticks/COUNTS_PER_SECOND,
            (double)decode_ticks/COUNTS_PER_SECOND,(double)depthformer_ticks/COUNTS_PER_SECOND,
            depthformer_cycles/200000000.);
        history_length=prompt_length-prompt_prefix;
        if(history_length+current_reply_length+2<BOARD_CAPACITY && turn_count<64) {
            memcpy(history_ids,prompt_ids+prompt_prefix,(size_t)history_length*4);
            memcpy(history_ids+history_length,current_reply,(size_t)current_reply_length*4);
            history_length+=current_reply_length;
            history_ids[history_length++]=7;
            uint32_t newline[8];int n=tokenize("\n",newline,8);
            memcpy(history_ids+history_length,newline,n*4);history_length+=n;
            history_feature_count=feature_count;
            memcpy(history_features,audio_features,(size_t)feature_count*8192);
            turn_ends[turn_count]=history_length;turn_features[turn_count++]=history_feature_count;
        } else {history_length=history_feature_count=turn_count=0;}
        publish(4,result,strlen(result));active=0;
    }
finish_tick:
    if(runtime_error || cancelled) {
        publish(5,error_text[0]?error_text:"Reply cancelled",strlen(error_text[0]?error_text:"Reply cancelled"));
        active=0;
    }
    in_tick=0;
}
