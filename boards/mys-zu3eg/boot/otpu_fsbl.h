/* openTPU additions to the MYIR FZ3B 4-GB FSBL. */
#ifndef OTPU_FSBL_H
#define OTPU_FSBL_H
#include "xil_types.h"
u32 OtpuBeforeBitstream(void);
u32 OtpuAfterBitstream(void);
#endif
