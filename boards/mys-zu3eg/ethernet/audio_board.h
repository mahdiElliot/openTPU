#ifndef OTPU_AUDIO_BOARD_H
#define OTPU_AUDIO_BOARD_H
#include <stdint.h>
#include <stddef.h>
void board_vector(int, const float *, const float *, float *, int);
void board_float_matmul(int, const float *, const float *, float *, int, int, int, int);
void board_conv(const float *,const float *,const float *,float *,
                int,int,int,int,int,int,int,int,int,int,int,int,int);
void board_rms(float *,const float *,const float *,int,int,float);
void board_rotate(float *,int,const float *,const float *);
void board_short_conv(float *,const float *,float [2][512],const float *,int,int);
void board_attention(float *,float *,float *,const float *,float [30][256],float [30][256],
                     const float *,const float *,const float *,const float *,int,int);
void board_mlp(float *,const void *,int);
void board_pl_invalidate(void);
void board_memory_error(void);
int board_audio_command(uint32_t, uint32_t, uint32_t, void **, uint32_t *);
void board_audio_tick(void);
void board_audio_disconnect(void);
void board_network_poll(void);
#endif
