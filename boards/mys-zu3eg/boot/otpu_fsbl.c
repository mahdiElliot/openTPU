/* Keep the FZ3B DDR/MIO initialization; configure the qualified openTPU ports. */
#include "otpu_fsbl.h"
#include "xil_io.h"
#include "xil_printf.h"
#include "sleep.h"

static u32 masked(UINTPTR address,u32 mask,u32 value) {
    u32 old=Xil_In32(address),wanted=(old&~mask)|(value&mask);
    if(old!=wanted)Xil_Out32(address,wanted);
    return (Xil_In32(address)&mask)==(value&mask)?0U:1U;
}

u32 OtpuBeforeBitstream(void) {
    /* These are the board-specific FZ3B settings, also checked on the live PS.
     * DDR is initialized by the original MYIR psu_init, never by generic XSA
     * defaults. Only the otherwise-300-MHz PL0 output divider changes here. */
    if(Xil_In32(0xff5e0020U)!=0x00015a00U ||
       Xil_In32(0xff5e0030U)!=0x00014800U ||
       (Xil_In32(0xfd070004U)&7U)!=1U ||
       (Xil_In32(0xfd070000U)&0xe30fbe3dU)!=0x81040010U ||
       (Xil_In32(0xfd070204U)&0x001f1f1fU)!=0x001f0909U ||
       (Xil_In32(0xfd070218U)&0x8f0f0f0fU)!=0x07070707U) {
        xil_printf("openTPU: FZ3B DDR/PLL startup mismatch\r\n");
        return 1U;
    }
    if(masked(0xff5e00c0U,0x013f3f07U,0x01010c02U))return 1U;
    usleep(1000U);
    xil_printf("openTPU: PL0 reference configured to 100 MHz\r\n");
    return 0U;
}

u32 OtpuAfterBitstream(void) {
    /* Same reset/width setup as the qualified hardware's psu_afi_config. */
    if(masked(0xfd1a0100U,0x00001f80U,0U) ||
       masked(0xff5e023cU,0x00080000U,0U) ||
       masked(0xff419000U,0x00000300U,0U))return 1U;
    for(unsigned hp=0;hp<2;++hp) {
        UINTPTR base=0xfd380000U+hp*0x10000U;
        /* 128-bit HP fabric width, static QoS zero, 16 reads and four writes. */
        if(masked(base,7U,0U) || masked(base+4U,15U,15U) ||
           masked(base+8U,15U,0U) || masked(base+0x14U,7U,0U) ||
           masked(base+0x18U,15U,3U) || masked(base+0x1cU,15U,0U))return 1U;
    }
    usleep(1000U);
    if(Xil_In32(0x80000000U)!=0x4f545055U ||
       Xil_In32(0x80000004U)!=0x00400204U ||
       Xil_In32(0x80000044U)!=200000U ||
       Xil_In32(0x8000009cU)!=0x7f88c1faU) {
        xil_printf("openTPU: accelerator identity/clock mismatch\r\n");
        return 1U;
    }
    xil_printf("openTPU: 200 MHz accelerator, HP0/HP1 ready\r\n");
    return 0U;
}
