"""Package the MYIR FZ3B SD boot chain with the qualified openTPU audio service."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess

from .jtag import ROOT
from .build_ethernet import TOOLS

VITIS=Path('/home/mahdi/vivado/Vitis/2022.2')
DEFAULT_PLATFORM=ROOT.parent/'Yolov3Tiny_acc/test_project/vitis/build/sd_boot_2026-11-10/workspace/fz3b_sd'
DEFAULT_HARDWARE=ROOT/'build/zu3eg/address_cache_20261105/hardware'
DEFAULT_DEPLOYMENT=ROOT/'build/zu3eg/lfm_board'


def sha256(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(8<<20),b''):digest.update(block)
    return digest.hexdigest()


def patch_hooks(text):
    text=text.replace('#include "psu_init.h"','#include "psu_init.h"\n#include "otpu_fsbl.h"')
    for name,call in [('XFsbl_HookBeforeBSDownload','OtpuBeforeBitstream()'),
                      ('XFsbl_HookAfterBSDownload','OtpuAfterBitstream()'),
                      ('XFsbl_HookBeforeHandoff','OtpuAfterBitstream()')]:
        match=re.search(r'u32 '+name+r'\([^)]*\)\s*\{',text)
        if match is None:raise ValueError(f'Missing vendor FSBL hook {name}')
        opening=match.end()-1;depth=1;end=opening+1
        while depth:
            depth+=(text[end]=='{')-(text[end]=='}');end+=1
        original=text[opening:end]
        if 'return Status;' not in original:raise ValueError(f'Unexpected FSBL hook {name}')
        text=text[:opening]+original.replace('return Status;',f'Status = {call};\n\treturn Status;')+text[end:]
    return text


def elf_segments(path):
    data=Path(path).read_bytes()
    if data[:6]!=b'\x7fELF\x02\x01':raise ValueError('Expected a little-endian ELF64 application')
    header=struct.unpack_from('<16sHHIQQQIHHHHHH',data)
    result=[]
    for index in range(header[10]):
        fields=struct.unpack_from('<IIQQQQQQ',data,header[5]+index*header[9])
        kind,flags,offset,virtual,physical,size,memory,align=fields
        if kind==1 and size:
            result.append(dict(address=physical,data=data[offset:offset+size],memory_bytes=memory))
    return header[4],result


def validate_boot_image(path,application):
    """Check header checksums and the initialized ELF bytes actually packaged."""
    data=Path(path).read_bytes()
    if len(data)<0xa0 or struct.unpack_from('<I',data,0x20)[0]!=0xaa995566 or struct.unpack_from('<I',data,0x24)[0]!=0x584c4e58:
        raise ValueError('Boot header lacks the Xilinx image identification word')
    if sum(struct.unpack_from('<11I',data,0x20))&0xffffffff!=0xffffffff:
        raise ValueError('Boot header checksum mismatch')
    if not struct.unpack_from('<I',data,0x34)[0]:raise ValueError('Missing BootROM PMU firmware')
    table=struct.unpack_from('<I',data,0x98)[0]
    if table+64>len(data):raise ValueError('Image header table is out of bounds')
    iht=struct.unpack_from('<16I',data,table)
    if sum(iht)&0xffffffff!=0xffffffff:raise ValueError('Image header table checksum mismatch')
    count=iht[1];offset=iht[2]*4;partitions=[];seen=set()
    while offset:
        if offset in seen or len(seen)>1024:raise ValueError('Invalid partition-header chain')
        seen.add(offset)
        if offset+64>len(data):raise ValueError('Partition header is out of bounds')
        words=struct.unpack_from('<16I',data,offset)
        if sum(words)&0xffffffff!=0xffffffff:raise ValueError('Partition header checksum mismatch')
        start=words[8]*4;size=words[0]*4
        if start+size>len(data):raise ValueError('Partition payload is out of bounds')
        partitions.append(dict(load=words[6]|(words[7]<<32),entry=words[4]|(words[5]<<32),
                               attributes=words[9],bytes=size,offset=start))
        offset=words[3]*4
    if len(partitions)<count:raise ValueError('Missing partition headers')
    entry,segments=elf_segments(application)
    app=[p for p in partitions if p['entry']==entry and p['attributes']&0xf00==0x100]
    if not app or app[0]['attributes']&7!=7:raise ValueError('Application is not A53-0 secure EL3')
    for segment in segments:
        matching=[p for p in partitions if p['load']<=segment['address'] and
                  segment['address']+len(segment['data'])<=p['load']+p['bytes']]
        if not matching:raise ValueError('Application ELF segment was not packaged')
        partition=matching[-1]
        at=partition['offset']+segment['address']-partition['load']
        if data[at:at+len(segment['data'])]!=segment['data']:
            raise ValueError('Packaged application bytes differ from monitor.elf')
    if not any(p['attributes']&0x70==0x20 for p in partitions):raise ValueError('Missing PL bitstream partition')
    return dict(partition_count=len(partitions),partitions=partitions,application_entry=entry,
                boot_header_checksum_valid=True,pmu_firmware_present=True,
                partition_checksums_valid=True,application_bytes_match=True)


def build(out,platform,hardware,deployment):
    out,platform,hardware,deployment=[Path(p).resolve() for p in (out,platform,hardware,deployment)]
    config=json.loads((hardware/'configuration.json').read_text())
    model=json.loads((deployment/'deployment.json').read_text())
    network=model.get('network',dict(board_address='172.16.142.169',host_address='172.16.142.168',prefix_length=24,port=8020))
    if config['target']!='mys-zu3eg:d64-m2-r6-cl2-fused' or config['core_mhz']!=200:
        raise ValueError('Use the qualified 200 MHz d64-m2-r6-cl2-fused bitstream')
    if model['target']!=config['target']:raise ValueError('Firmware/model target differs from hardware')
    vendor=platform/'zynqmp_fsbl'
    init=(vendor/'psu_init.c').read_text()
    if not all(value in init for value in ('0x81040010','0x001F0909','0x07070707','0x00015A00','0x00014800')):
        raise ValueError('The FSBL source is not the checked FZ3B 4-GB DDR/PLL preset')
    fsbl=out/'fsbl'
    if fsbl.exists():raise FileExistsError(f'Use a fresh build directory: {fsbl}')
    out.mkdir(parents=True,exist_ok=True)
    shutil.copytree(vendor,fsbl,ignore=shutil.ignore_patterns('*.o','*.d','*.elf','.Xil'))
    hooks=fsbl/'xfsbl_hooks.c';hooks.write_text(patch_hooks(hooks.read_text()))
    for name in ('otpu_fsbl.c','otpu_fsbl.h'):
        shutil.copy2(ROOT/'boards/mys-zu3eg/boot'/name,fsbl/name)
    env=dict(os.environ,PATH=str(TOOLS)+':'+os.environ['PATH'])
    env.pop('LD_PRELOAD',None)
    with (out/'fsbl_build.log').open('w') as log:
        subprocess.run(['make','-C',str(fsbl),'-j1'],env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
    components=out/'components';components.mkdir(exist_ok=True)
    inputs={'fsbl_a53.elf':fsbl/'fsbl_a53.elf','pmufw.elf':platform/'zynqmp_pmufw/pmufw.elf',
            'opentpu_zu3eg.bit':hardware/'opentpu_zu3eg.bit','monitor.elf':deployment/'monitor.elf'}
    for name,source in inputs.items():shutil.copy2(source,components/name)
    bif='''the_ROM_image:
{
    [bootloader, destination_cpu=a53-0] components/fsbl_a53.elf
    [pmufw_image] components/pmufw.elf
    [destination_device=pl] components/opentpu_zu3eg.bit
    [destination_cpu=a53-0, exception_level=el-3, trustzone=secure] components/monitor.elf
}
'''
    (out/'boot.bif').write_text(bif)
    sd=out/'sd_card';sd.mkdir(exist_ok=True)
    bootgen=VITIS/'bin/bootgen'
    with (out/'bootgen.log').open('w') as log:
        subprocess.run([str(bootgen),'-arch','zynqmp','-image','boot.bif','-o','sd_card/BOOT.BIN','-w','on'],
                       cwd=out,env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
    with (out/'boot_headers.log').open('w') as log:
        subprocess.run([str(bootgen),'-arch','zynqmp','-read','sd_card/BOOT.BIN'],cwd=out,env=env,
                       stdout=log,stderr=subprocess.STDOUT,check=True)
    verification=validate_boot_image(sd/'BOOT.BIN',components/'monitor.elf')
    files={name:dict(bytes=(components/name).stat().st_size,sha256=sha256(components/name)) for name in inputs}
    files['BOOT.BIN']=dict(bytes=(sd/'BOOT.BIN').stat().st_size,sha256=sha256(sd/'BOOT.BIN'))
    manifest=dict(board='MYIR FZ3B / MYS-ZU3EG-8E4D, 4 GB DDR',target=config['target'],
        core_mhz=200,pl_input_mhz=100,firmware_id=model['firmware_id'],model_image_bytes=model['image_bytes'],
        inputs=files,verification=verification,network=network,fsbl_psu_init_sha256=sha256(fsbl/'psu_init.c'),
        original_psu_init_sha256=sha256(vendor/'psu_init.c'),sd_power_on_verified=False)
    (out/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    (sd/'SHA256SUMS').write_text(files['BOOT.BIN']['sha256']+'  BOOT.BIN\n')
    (sd/'README_SD_BOOT.txt').write_text('''openTPU LFM voice SD boot for MYIR FZ3B / MYS-ZU3EG-8E4D (4-GB DDR)

1. Copy BOOT.BIN to the root of the SD card's FAT32 boot partition.
   Retain a backup of the card's previous BOOT.BIN. No formatting is required
   when a suitable FAT32 boot partition already exists.
2. Safely eject the card. Power off the FPGA, insert the card and select SD1
   boot using the board's boot-mode switch, then power on. This board was
   observed in SD1 boot mode (ZynqMP boot-mode value 0x5).
3. Connect the dedicated Ethernet cable. The audio service uses
   @BOARD@:@PORT@; the laptop uses @HOST@/@PREFIX@.
4. Start run_voice_ui.sh or run_voice_ui.cmd. The UI uploads the prepared
   image.bin from the laptop over Ethernet on the first connection after boot.

BOOT.BIN already contains FSBL, PMU firmware, the qualified 200-MHz bitstream
and the matching Arm audio service. Keep image.bin and deployment.json in
the laptop's openTPU/build/zu3eg/lfm_board/ directory, not on this SD card.
No Vivado/JTAG is used by the laptop client.

This is an exclusive bare-metal image: do not start Linux/U-Boot alongside it.
Build/header/ELF checks have passed. SD cold-boot verification is recorded in
the build manifest; do not infer it from a successful Bootgen build alone.
'''.replace('@BOARD@',network['board_address']).replace('@HOST@',network['host_address'])
       .replace('@PORT@',str(network['port'])).replace('@PREFIX@',str(network['prefix_length'])))
    print('SD_BOOT_COMPLETE',sd/'BOOT.BIN',flush=True)
    return manifest


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=ROOT/'build/zu3eg/lfm_sd_boot/release')
    parser.add_argument('--platform',type=Path,default=DEFAULT_PLATFORM)
    parser.add_argument('--hardware',type=Path,default=DEFAULT_HARDWARE)
    parser.add_argument('--deployment',type=Path,default=DEFAULT_DEPLOYMENT)
    args=parser.parse_args()
    build(args.out,args.platform,args.hardware,args.deployment)


if __name__=='__main__':main()
