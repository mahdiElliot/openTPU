"""Persistent NetworkManager configuration for a dedicated FPGA Ethernet port."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

from .voice_client import ROOT,network_values,save_settings


def command(args):
    return subprocess.check_output(args,text=True,timeout=20).strip()


def select_adapter(adapters,requested=None):
    eligible=[a for a in adapters if not a['default_route']]
    if requested:
        selected=next((a for a in adapters if a['name']==requested),None)
        if selected is None:
            raise ValueError(f'{requested} is not a physical Ethernet interface')
        if selected['default_route']:
            raise ValueError(f'{requested} carries a default route; use a dedicated Ethernet port for the FPGA')
        return selected
    active=[a for a in eligible if a['up']]
    choices=active or eligible
    if len(choices)==1:
        return choices[0]
    if not choices:
        raise ValueError('No dedicated Ethernet interface found. Connect an Ethernet/USB-Ethernet adapter.')
    for index,adapter in enumerate(choices,1):
        print(f"{index}. {adapter['name']} ({'link up' if adapter['up'] else 'link down'})")
    if not sys.stdin.isatty():
        raise ValueError('Multiple Ethernet ports found; rerun install.sh --interface NAME')
    answer=input('FPGA Ethernet port number: ').strip()
    if not answer.isdigit() or not 1<=int(answer)<=len(choices):
        raise ValueError('Invalid Ethernet port number')
    return choices[int(answer)-1]


def adapters():
    links=json.loads(command(['ip','-j','link','show']))
    routes=json.loads(command(['ip','-j','-4','route','show','default']))
    routes+=json.loads(command(['ip','-j','-6','route','show','default']))
    default={route.get('dev') for route in routes}
    result=[]
    for link in links:
        name=link['ifname']
        sysfs=Path('/sys/class/net')/name
        if (sysfs/'device').exists() and not (sysfs/'wireless').exists() and link.get('link_type')=='ether':
            result.append(dict(name=name,up=link.get('operstate')=='UP',default_route=name in default))
    return result


def configure(interface,host,board,prefix,*,dry_run=False):
    host,board,prefix=network_values(host,board,prefix)
    profile='opentpu-fpga-'+interface
    known=command(['nmcli','-g','connection.id','connection','show']).splitlines()
    active=command(['nmcli','-g','GENERAL.CONNECTION','device','show',interface])
    commands=[]
    if profile not in known:
        commands.append(['nmcli','connection','add','type','ethernet','ifname',interface,
                         'con-name',profile])
    commands.extend([
        ['nmcli','connection','modify',profile,'connection.interface-name',interface,
         'connection.autoconnect','yes','connection.autoconnect-priority','100',
         'ipv4.method','manual','ipv4.addresses',f'{host}/{prefix}',
         'ipv4.gateway','','ipv4.dns','','ipv4.never-default','yes',
         'ipv4.routes',f'{board}/32 0.0.0.0 5','ipv6.method','disabled'],
        (['nmcli','-w','15','device','reapply',interface] if active==profile else
         ['nmcli','-w','15','connection','up',profile,'ifname',interface])])
    if not dry_run:
        backup=ROOT/f'build/voice_client/network_before_linux_{interface}.json'
        backup.parent.mkdir(parents=True,exist_ok=True)
        if not backup.exists():
            backup.write_text(json.dumps(dict(interface=interface,
                addresses=json.loads(command(['ip','-j','address','show','dev',interface])),
                connections=command(['nmcli','-f','NAME,UUID,DEVICE','connection','show'])),indent=2)+'\n')
    for args in commands:
        if dry_run:
            print(' '.join(shlex.quote(s) for s in ['sudo',*args]))
        else:
            elevated=['sudo',*args] if os.geteuid()!=0 else args
            try:
                subprocess.run(elevated,check=True,timeout=25)
            except subprocess.CalledProcessError:
                carrier=Path('/sys/class/net')/interface/'carrier'
                try:
                    linked=carrier.read_text().strip()=='1'
                except OSError:
                    linked=False
                if args[3:5] in (['connection','up'],['device','reapply']) and not linked:
                    save_settings(host,board,prefix,interface)
                    print('Ethernet profile saved. It will activate when the FPGA cable has a link.')
                    return
                raise
    if not dry_run:
        for _ in range(20):
            values=json.loads(command(['ip','-j','-4','address','show','dev',interface]))
            if any(a.get('local')==host and a.get('prefixlen')==prefix for v in values for a in v.get('addr_info',[])):
                save_settings(host,board,prefix,interface)
                return
            time.sleep(.25)
        raise RuntimeError('The selected interface did not acquire the FPGA address')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interface')
    parser.add_argument('--host-address',default='172.16.142.168')
    parser.add_argument('--board-address',default='172.16.142.169')
    parser.add_argument('--prefix',type=int,default=24)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    try:
        selected=select_adapter(adapters(),args.interface)
        print('FPGA Ethernet interface: '+selected['name'])
        configure(selected['name'],args.host_address,args.board_address,args.prefix,dry_run=args.dry_run)
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
        parser.exit(1,f'Ethernet setup: {error}\n')


if __name__=='__main__':
    main()
