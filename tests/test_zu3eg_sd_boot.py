"""Boot package integrity and register changes, without programming the board."""
import ctypes
from pathlib import Path
import struct
import subprocess

import pytest

from tools.zu3eg.build_sd_boot import patch_hooks,validate_boot_image


def test_only_the_three_fsbl_extension_hooks_change():
    source='#include "psu_init.h"\n'+''.join(
        f'u32 {name}(void) {{ u32 Status=0; return Status; }}\n'
        for name in ('XFsbl_HookBeforeBSDownload','XFsbl_HookAfterBSDownload',
                     'XFsbl_HookBeforeHandoff','XFsbl_HookPsuInit'))
    result=patch_hooks(source)
    assert 'Status = OtpuBeforeBitstream();' in result
    assert result.count('Status = OtpuAfterBitstream();')==2
    assert 'u32 XFsbl_HookPsuInit(void) { u32 Status=0; return Status; }' in result


def boot_fixture(tmp_path):
    payload=b'Bare-metal Arm application data!'
    payload=payload.ljust(32,b'\0')
    elf=bytearray(256+len(payload))
    ident=b'\x7fELF\x02\x01'+bytes(10)
    struct.pack_into('<16sHHIQQQIHHHHHH',elf,0,ident,2,183,1,0x100000,64,0,0,64,56,1,0,0,0)
    struct.pack_into('<IIQQQQQQ',elf,64,1,7,256,0x100000,0x100000,len(payload),len(payload),64)
    elf[256:]=payload
    application=tmp_path/'monitor.elf';application.write_bytes(elf)
    image=bytearray(4096)
    struct.pack_into('<10I',image,0x20,0xaa995566,0x584c4e58,0,0xfffc0000,0x400,16,16,64,64,0x800)
    checksum=(~sum(struct.unpack_from('<10I',image,0x20)))&0xffffffff
    struct.pack_into('<I',image,0x48,checksum)
    struct.pack_into('<I',image,0x98,0x100)
    iht=[0x01020000,3,0x200//4]+[0]*13
    iht[15]=(~sum(iht))&0xffffffff;struct.pack_into('<16I',image,0x100,*iht)
    for index,(load,entry,attributes) in enumerate([(0xfffc0000,0xfffc0000,0x116),(0xffffffff,0,0x26),(0x100000,0x100000,0x117)]):
        data_at=0x400+index*64
        words=[8,8,8,(0x200+(index+1)*64)//4 if index<2 else 0,
               entry,0,load,0,data_at//4,attributes,1,0,0,0,index,0]
        words[15]=(~sum(words))&0xffffffff
        struct.pack_into('<16I',image,0x200+index*64,*words)
    image[0x480:0x480+len(payload)]=payload
    path=tmp_path/'BOOT.BIN';path.write_bytes(image)
    return path,application,image


def test_boot_headers_and_packaged_application_are_verified(tmp_path):
    path,application,_=boot_fixture(tmp_path)
    checked=validate_boot_image(path,application)
    assert checked['partition_count']==3 and checked['application_entry']==0x100000
    assert checked['pmu_firmware_present'] and checked['application_bytes_match']


@pytest.mark.parametrize('offset,error',[(0x48,'Boot header checksum'),(0x100,'Image header table checksum'),
                                       (0x200,'Partition header checksum'),(0x480,'application bytes')])
def test_corrupted_boot_artifacts_are_rejected(tmp_path,offset,error):
    path,application,image=boot_fixture(tmp_path)
    image[offset]^=1;path.write_bytes(image)
    with pytest.raises(ValueError,match=error):validate_boot_image(path,application)


def test_fsbl_helpers_preserve_ddr_and_set_only_qualified_clock_and_axi_fields(tmp_path):
    root=Path(__file__).resolve().parents[1]
    (tmp_path/'xil_types.h').write_text('#include <stdint.h>\ntypedef uint32_t u32; typedef uintptr_t UINTPTR;\n')
    (tmp_path/'xil_io.h').write_text('#include "xil_types.h"\nu32 Xil_In32(UINTPTR); void Xil_Out32(UINTPTR,u32);\n')
    (tmp_path/'xil_printf.h').write_text('void xil_printf(const char*,...);\n')
    (tmp_path/'sleep.h').write_text('void usleep(unsigned);\n')
    mock=tmp_path/'mock.c'
    mock.write_text(r'''
#include "xil_types.h"
static struct {UINTPTR address;u32 value;} regs[64];static unsigned count,writes;
u32 Xil_In32(UINTPTR a){for(unsigned j=0;j<count;++j)if(regs[j].address==a)return regs[j].value;return 0;}
void set(UINTPTR a,u32 v){for(unsigned j=0;j<count;++j)if(regs[j].address==a){regs[j].value=v;return;}regs[count].address=a;regs[count++].value=v;}
void Xil_Out32(UINTPTR a,u32 v){++writes;set(a,v);}
void xil_printf(const char*a,...){(void)a;}void usleep(unsigned n){(void)n;}
unsigned write_count(void){return writes;}
void initialize(void){count=writes=0;
set(0xff5e0020,0x15a00);set(0xff5e0030,0x14800);set(0xff5e00c0,0x01010402);
set(0xfd070004,1);set(0xfd070000,0x81040010);set(0xfd070204,0x1f0909);set(0xfd070218,0x07070707);
set(0x80000000,0x4f545055);set(0x80000004,0x400204);set(0x80000044,200000);set(0x8000009c,0x7f88c1fa);
set(0xfd380000,0x3b1);set(0xfd390000,0x3b0);}
''')
    lib=tmp_path/'boot_mock.so'
    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-shared','-fPIC','-I'+str(tmp_path),
        '-I'+str(root/'boards/mys-zu3eg/boot'),str(mock),str(root/'boards/mys-zu3eg/boot/otpu_fsbl.c'),'-o',str(lib)],check=True)
    dll=ctypes.CDLL(str(lib))
    dll.set.argtypes=[ctypes.c_size_t,ctypes.c_uint32];dll.Xil_In32.argtypes=[ctypes.c_size_t];dll.Xil_In32.restype=ctypes.c_uint32
    dll.initialize()
    assert dll.OtpuBeforeBitstream()==0 and dll.OtpuAfterBitstream()==0
    assert dll.Xil_In32(0xff5e00c0)==0x01010c02
    for base in [0xfd380000,0xfd390000]:
        assert dll.Xil_In32(base)&7==0
        assert dll.Xil_In32(base+4)&15==15
        assert dll.Xil_In32(base+0x18)&15==3
    assert dll.Xil_In32(0xfd070000)==0x81040010
    dll.initialize();dll.set(0xff5e0030,0x13000)
    assert dll.OtpuBeforeBitstream()!=0 and dll.write_count()==0
    dll.initialize();dll.set(0x8000009c,0)
    assert dll.OtpuAfterBitstream()!=0
