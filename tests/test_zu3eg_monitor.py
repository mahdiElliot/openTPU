"""Exercise the real monitor parser with fragmented TCP packets and fake MMIO."""
import ctypes as C
from pathlib import Path
import struct
import subprocess

import pytest


@pytest.fixture(scope='module')
def monitor(tmp_path_factory):
    root = tmp_path_factory.mktemp('monitor')
    headers = {
        'lwip/tcp.h': '''#pragma once
#include <stdint.h>
#include <stddef.h>
typedef int err_t; typedef uint16_t u16_t;
struct tcp_pcb {int unused;};
struct pbuf {void *payload; u16_t len,tot_len; struct pbuf *next;};
#define ERR_OK 0
#define ERR_ABRT -13
#define TCP_WRITE_FLAG_COPY 1
#define IPADDR_TYPE_V4 0
#define IP_ANY_TYPE NULL
unsigned tcp_sndbuf(struct tcp_pcb*);
err_t tcp_write(struct tcp_pcb*,const void*,unsigned,int);
void tcp_output(struct tcp_pcb*); void tcp_abort(struct tcp_pcb*);
void pbuf_free(struct pbuf*); void tcp_recved(struct tcp_pcb*,unsigned);
err_t tcp_close(struct tcp_pcb*);
struct tcp_pcb *tcp_new_ip_type(int); struct tcp_pcb *tcp_listen(struct tcp_pcb*);
err_t tcp_bind(struct tcp_pcb*,void*,int);
#define tcp_arg(p,f) ((void)(p),(void)(f))
#define tcp_recv(p,f) ((void)(p),(void)(f))
#define tcp_sent(p,f) ((void)(p),(void)(f))
#define tcp_err(p,f) ((void)(p),(void)(f))
#define tcp_accept(p,f) ((void)(p),(void)(f))
#define tcp_nagle_disable(p) ((void)(p))
''',
        'xil_cache.h': '#include <stdint.h>\nvoid Xil_DCacheInvalidateRange(uintptr_t,unsigned);\nvoid Xil_DCacheFlushRange(uintptr_t,unsigned);\n',
        'xil_io.h': '#include <stdint.h>\nuint32_t Xil_In32(uintptr_t);\nvoid Xil_Out32(uintptr_t,uint32_t);\n',
        'xil_printf.h': '#define xil_printf(...) ((void)0)\n',
        'xtime_l.h': '#include <stdint.h>\ntypedef uint64_t XTime;\n#define COUNTS_PER_SECOND 1000\nvoid XTime_GetTime(XTime*);\n',
        'netif/xadapter.h': '#pragma once\nstruct netif {int unused;};\nvoid eth_link_detect(struct netif*);\n',
    }
    for name, text in headers.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    original = Path(__file__).resolve().parents[1] / 'boards/mys-zu3eg/ethernet/monitor.c'
    source = root / 'test.c'
    source.write_text('#include <stdlib.h>\n#include <stdint.h>\n#include <string.h>\n'
        'static unsigned char ddr[8<<20];\n'
        'static void *translate(const void *p){uintptr_t a=(uintptr_t)p;'
        'return a>=0x10000000 && a<0x10800000 ? ddr+a-0x10000000 : (void*)p;}\n'
        'static void *mon_memcpy(void *d,const void *s,size_t n){return memcpy(translate(d),translate(s),n);}\n'
        '#define memcpy mon_memcpy\n#include "' + str(original) + '"\n#undef memcpy\n' + r'''
static struct tcp_pcb pcb;
static struct netif net;
struct netif *echo_netif = &net;
static unsigned char tx[4<<20]; static unsigned txlen,aborted,go;
static uint64_t tick;
unsigned tcp_sndbuf(struct tcp_pcb *p) {(void)p;return 65535;}
err_t tcp_write(struct tcp_pcb *p,const void *data,unsigned size,int flags) {
    (void)p;(void)flags; if(txlen+size>sizeof(tx))abort();
    memcpy(tx+txlen,translate(data),size);txlen+=size;return 0;
}
void tcp_output(struct tcp_pcb *p){(void)p;}
void tcp_abort(struct tcp_pcb *p){(void)p;aborted++;}
void pbuf_free(struct pbuf *p){(void)p;}
void tcp_recved(struct tcp_pcb *p,unsigned n){(void)p;(void)n;}
err_t tcp_close(struct tcp_pcb *p){(void)p;return 0;}
struct tcp_pcb *tcp_new_ip_type(int a){(void)a;return &pcb;}
struct tcp_pcb *tcp_listen(struct tcp_pcb *p){return p;}
err_t tcp_bind(struct tcp_pcb *p,void *a,int b){(void)p;(void)a;(void)b;return 0;}
void Xil_DCacheInvalidateRange(uintptr_t a,unsigned n){(void)a;(void)n;}
void Xil_DCacheFlushRange(uintptr_t a,unsigned n){(void)a;(void)n;}
uint32_t Xil_In32(uintptr_t a){
    if(a==CSR+0xc)return 9;if(a==CSR+0x18)return 123;if(a==CSR+0x20)return 3;return 0;
}
void Xil_Out32(uintptr_t a,uint32_t v){if(a==CSR+8 && v==5)go++;}
void XTime_GetTime(XTime *value){*value=++tick;}
void eth_link_detect(struct netif *n){(void)n;}
void tcp_fasttmr(void){} void tcp_slowtmr(void){}
int mon_reset(void){
    memset(ddr,0,sizeof(ddr));
    txlen=aborted=go=0;client=NULL;return accepted(NULL,&pcb,0);
}
int mon_feed(unsigned char *data,unsigned size){
    struct pbuf p={data,(u16_t)size,(u16_t)size,NULL};return received(NULL,&pcb,&p,0);
}
void mon_poll(void){for(int i=0;i<4;i++)transfer_data();}
void *mon_tx(void){return tx;}
unsigned mon_size(void){return txlen;}
unsigned mon_aborted(void){return aborted;}
unsigned mon_go(void){return go;}
void *mon_pointer(uint32_t address){return translate((void*)(uintptr_t)address);}
''')
    output = root / 'monitor.so'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-Wno-misleading-indentation', '-shared', '-fPIC', '-I' + str(root),
                    str(source), '-o', str(output)], check=True)
    lib = C.CDLL(str(output))
    lib.mon_tx.restype = C.c_void_p
    lib.mon_pointer.argtypes = [C.c_uint32]
    lib.mon_pointer.restype = C.c_void_p
    lib.mon_feed.argtypes = [C.c_void_p, C.c_uint]
    yield lib


def reset(monitor):
    assert monitor.mon_reset() == 0


def feed(monitor, data, fragment=17):
    result = 0
    for at in range(0, len(data), fragment):
        part = C.create_string_buffer(data[at:at + fragment])
        result = monitor.mon_feed(part, len(part) - 1)
        if result:
            break
    return result


def test_monitor_combined_request_survives_every_descriptor_boundary(monitor):
    code, inputs = bytes(range(32)), b'abcdefghijklmnop'
    expected = bytes(range(48))
    for fragment in (1, 3, 17, 52, 4096):
        reset(monitor)
        C.memmove(monitor.mon_pointer(0x10100000), expected, len(expected))
        descriptor = struct.pack('<13I', len(code), 0x10000000, len(inputs),
                                  0x10100000, len(expected), *([0] * 8))
        request = struct.pack('<4I', 6, 3 << 20, len(descriptor) + len(code) + len(inputs), 1)
        request += descriptor + code + inputs
        assert feed(monitor, request[:-1], fragment) == 0
        assert monitor.mon_go() == 0
        assert feed(monitor, request[-1:], 1) == 0
        monitor.mon_poll()
        reply = C.string_at(monitor.mon_tx(), monitor.mon_size())
        assert reply == struct.pack('<6I', 0, 16 + len(expected), 123, 0, 3, 9) + expected
        assert C.string_at(monitor.mon_pointer(0x10300000), len(code)) == code
        assert C.string_at(monitor.mon_pointer(0x10000000), len(inputs)) == inputs
        assert monitor.mon_go() == 1


def test_monitor_rejects_invalid_exec_before_ddr_writes(monitor):
    reset(monitor)
    descriptor = struct.pack('<13I', 32, 0x80000000, 16, 0x10100000, 4, *([0] * 8))
    request = struct.pack('<4I', 6, 3 << 20, 52 + 32 + 16, 1) + descriptor + bytes(48)
    assert feed(monitor, request, 4096) == -13
    assert monitor.mon_aborted() == 1
    assert monitor.mon_go() == 0
    assert C.string_at(monitor.mon_pointer(0x10300000), 32) == bytes(32)


def test_monitor_keeps_original_read_write_protocol(monitor):
    reset(monitor)
    assert feed(monitor, struct.pack('<4I', 1, 0x10001000, 4, 0) + b'abcd') == 0
    assert C.string_at(monitor.mon_pointer(0x10001000), 4) == b'abcd'
    assert feed(monitor, struct.pack('<4I', 2, 0x10001000, 4, 0)) == 0
    assert C.string_at(monitor.mon_tx(), monitor.mon_size()) == struct.pack('<4I', 0, 0, 0, 4) + b'abcd'
