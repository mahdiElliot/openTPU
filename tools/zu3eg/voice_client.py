"""Portable Ethernet-only voice client and installation checks (no Vivado)."""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import socket
import struct
import sys
import sysconfig

ROOT=Path(__file__).resolve().parents[2]
SETTINGS=ROOT/'build/voice_client/client.json'
DEPLOYMENT=ROOT/'build/zu3eg/lfm_board'


def network_values(host,board,prefix):
    host=ipaddress.IPv4Interface(f'{host}/{prefix}')
    board=ipaddress.IPv4Address(board)
    if not 1<=host.network.prefixlen<=30 or board not in host.network or board==host.ip:
        raise ValueError('Use different host and FPGA IPv4 addresses in the same /1../30 subnet')
    for address in (host.ip,board):
        if address in (host.network.network_address,host.network.broadcast_address) or address.is_loopback or address.is_multicast:
            raise ValueError('Host and FPGA addresses must be usable unicast addresses')
    return str(host.ip),str(board),host.network.prefixlen


def check_assets(directory=DEPLOYMENT,verify_hash=False):
    directory=Path(directory)
    manifest=directory/'deployment.json'
    image=directory/'image.bin'
    for path in (manifest,image):
        if not path.is_file():
            raise FileNotFoundError(f'Copy the prepared board deployment first; missing {path}')
    config=json.loads(manifest.read_text(encoding='utf-8'))
    if image.stat().st_size!=config['image_bytes']:
        raise ValueError('image.bin size does not match deployment.json; copy the matching files again')
    if not isinstance(config['profile'],dict) or not isinstance(config['firmware_id'],int):
        raise ValueError('The copied deployment manifest is incomplete')
    if verify_hash and config.get('image_sha256'):
        digest=hashlib.sha256()
        with image.open('rb') as stream:
            for block in iter(lambda:stream.read(8<<20),b''):
                digest.update(block)
        if digest.hexdigest()!=config['image_sha256']:
            raise ValueError('image.bin SHA-256 does not match deployment.json')
    return config


def save_settings(host,board,prefix,interface=None,path=SETTINGS):
    host,board,prefix=network_values(host,board,prefix)
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    config=dict(host_address=host,board_address=board,prefix_length=prefix,interface=interface,
                client_only=True)
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(config,indent=2)+'\n',encoding='utf-8')
    temporary.replace(path)
    return config


def load_settings(path=SETTINGS):
    path=Path(path)
    if not path.exists():
        return dict(host_address='172.16.142.168',board_address='172.16.142.169',prefix_length=24)
    config=json.loads(path.read_text(encoding='utf-8'))
    network_values(config['host_address'],config['board_address'],config['prefix_length'])
    return config


def receive(sock,count):
    result=bytearray()
    while len(result)<count:
        part=sock.recv(count-len(result))
        if not part:
            raise ConnectionError('The board closed its Ethernet connection')
        result.extend(part)
    return bytes(result)


def probe(board,expected=None):
    """Read capabilities/firmware only; never reset, upload or run the FPGA."""
    with socket.create_connection((board,8020),timeout=3) as sock:
        sock.settimeout(3)
        def request(op):
            sock.sendall(struct.pack('<4I',op,0,0,0))
            error,count=struct.unpack('<2I',receive(sock,8))
            if error or count>64:
                raise ConnectionError('The endpoint is not the expected openTPU service')
            return receive(sock,count)
        data=request(8)
        if len(data)!=12:
            raise ConnectionError('The board returned invalid capabilities')
        magic,version,flags=struct.unpack('<3I',data)
        if magic!=0x4f545055 or version!=2 or not flags&2:
            raise ConnectionError('The board needs the openTPU Arm audio firmware')
        state=request(24)
        if len(state)!=12:
            raise ConnectionError('The board returned invalid firmware status')
        size,ready,identity=struct.unpack('<3I',state)
        if expected and (size!=expected['image_bytes'] or identity!=expected['firmware_id']):
            raise ConnectionError('Boot the board with the firmware matching the copied deployment')
        return dict(firmware_id=identity,model_ready=bool(ready),image_bytes=size)


def check_runtime():
    if not (3,10)<=sys.version_info[:2]<(3,14) or sys.maxsize<=2**32:
        raise RuntimeError('The pinned voice client needs 64-bit Python 3.10 through 3.13')
    if sysconfig.get_config_var('Py_GIL_DISABLED'):
        raise RuntimeError('Use the standard Python build for the PySide6 wheels')
    import typing_extensions  # before Qt's signature support
    import numpy as np
    from PySide6 import QtCore,QtGui,QtMultimedia,QtWidgets
    from .pc_waveform import prepare,WaveformReconstructor
    prepare()
    renderer=WaveformReconstructor()
    features=np.zeros((6,1282),np.float32)
    features[:,:641]=-9
    renderer.append(0,features)
    renderer.finish(6)
    if len(renderer.take_phrase(final=True))!=3840:
        raise RuntimeError('The waveform self-check failed')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-install',action='store_true')
    parser.add_argument('--assets-only',action='store_true')
    parser.add_argument('--probe',action='store_true')
    parser.add_argument('--write-settings',action='store_true')
    parser.add_argument('--validate-network',action='store_true')
    parser.add_argument('--host-address',default='172.16.142.168')
    parser.add_argument('--board-address',default='172.16.142.169')
    parser.add_argument('--prefix',type=int,default=24)
    parser.add_argument('--interface')
    options,extra=parser.parse_known_args(argv)
    try:
        if options.validate_network:
            network_values(options.host_address,options.board_address,options.prefix)
            print('IPv4 host, FPGA and subnet settings are valid.')
            return 0
        if options.write_settings:
            save_settings(options.host_address,options.board_address,options.prefix,options.interface)
            print(f'Client settings saved to {SETTINGS}')
            return 0
        config=check_assets(verify_hash=options.check_install)
        if options.assets_only:
            print('Prepared board image and deployment manifest are present.')
            return 0
        if options.check_install:
            check_runtime()
            print('Python, Qt, waveform reconstruction and model image checks passed.')
            return 0
        if options.probe:
            try:
                status=probe(options.board_address,config)
            except (OSError,ConnectionError) as error:
                print(f'Client installed; board check pending: {error}.\n'
                      'Power/boot the FPGA with its matching design and Arm service, then start the UI.')
                return 0
            print('FPGA audio service ready: '+json.dumps(status))
            return 0
        settings=load_settings()
        from . import voice_ui
        sys.argv=[sys.argv[0],'--client-only','--address',settings['board_address'],
                  '--output-directory',str(ROOT/'voice_chats'),*extra]
        voice_ui.main()
    except (OSError,ValueError,KeyError,RuntimeError,ImportError) as error:
        parser.exit(1,f'Voice client: {error}\n')


if __name__=='__main__':
    raise SystemExit(main())
