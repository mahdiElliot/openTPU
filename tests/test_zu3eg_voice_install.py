"""Portable client checks and installer plans without OS/network mutations."""
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys

import pytest

from tools.zu3eg import voice_client as client
from tools.zu3eg import install_voice_network as network


@pytest.fixture
def deployment(tmp_path):
    image=b'resident board image'
    (tmp_path/'image.bin').write_bytes(image)
    config=dict(image_bytes=len(image),image_sha256=hashlib.sha256(image).hexdigest(),
                firmware_id=1309044722,profile=dict(codec_frames=500,mel_frames=512))
    (tmp_path/'deployment.json').write_text(json.dumps(config))
    return tmp_path,config


def test_deployment_check_validates_copy_and_hash(deployment):
    path,config=deployment
    assert client.check_assets(path,verify_hash=True)==config
    (path/'image.bin').write_bytes(b'x'*config['image_bytes'])
    with pytest.raises(ValueError,match='SHA-256'):
        client.check_assets(path,verify_hash=True)
    (path/'image.bin').write_bytes(b'x')
    with pytest.raises(ValueError,match='size'):
        client.check_assets(path)


@pytest.mark.parametrize('host,board,prefix',[
    ('192.168.200.1','192.168.200.1',24),('192.168.200.1','192.168.201.2',24),
    ('192.168.200.0','192.168.200.2',24),('192.168.200.1','192.168.200.255',24),
    ('192.168.200.1','192.168.200.2',31),('127.0.0.1','127.0.0.2',24)])
def test_invalid_network_values_stop_before_configuration(host,board,prefix):
    with pytest.raises(ValueError):
        client.network_values(host,board,prefix)


def test_settings_support_spaces_and_custom_network(tmp_path):
    path=tmp_path/'client with spaces'/'settings.json'
    value=client.save_settings('10.2.3.1','10.2.3.2',24,'Ethernet 2',path)
    assert client.load_settings(path)==value
    assert value['client_only'] is True
    assert not path.with_suffix('.tmp').exists()


def test_adapter_selection_avoids_the_internet_port_and_wifi():
    adapters=[dict(name='internet0',up=True,default_route=True),
              dict(name='fpga0',up=True,default_route=False),
              dict(name='unused0',up=False,default_route=False)]
    assert network.select_adapter(adapters)['name']=='fpga0'
    with pytest.raises(ValueError,match='default route'):
        network.select_adapter(adapters,'internet0')
    assert network.select_adapter(adapters,'unused0')['name']=='unused0'


def test_ambiguous_adapter_in_unattended_setup_requires_a_name(monkeypatch):
    adapters=[dict(name=name,up=True,default_route=False) for name in ('eth0','eth1')]
    monkeypatch.setattr(sys.stdin,'isatty',lambda:False)
    with pytest.raises(ValueError,match='--interface'):
        network.select_adapter(adapters)


def test_network_dry_run_preserves_profile_and_gateway(monkeypatch,capsys):
    monkeypatch.setattr(network,'command',lambda args:'opentpu-fpga-fpga0')
    monkeypatch.setattr(network.subprocess,'run',lambda *a,**k:pytest.fail('changed network'))
    network.configure('fpga0','192.168.200.1','192.168.200.2',24,dry_run=True)
    plan=capsys.readouterr().out
    assert 'connection add' not in plan
    assert 'connection.autoconnect yes' in plan
    assert 'ipv4.never-default yes' in plan
    assert '192.168.200.2/32' in plan
    assert 'connection delete' not in plan
    assert 'device reapply' in plan


def test_repeated_linux_setup_reapplies_the_owned_profile_without_link_restart(monkeypatch,tmp_path):
    changes=[];settings=[]
    def command(args):
        if args[:2]==['ip','-j']:
            return json.dumps([dict(addr_info=[dict(local='192.168.200.1',prefixlen=24)])])
        return 'opentpu-fpga-fpga0'
    monkeypatch.setattr(network,'ROOT',tmp_path)
    monkeypatch.setattr(network,'command',command)
    monkeypatch.setattr(network.os,'geteuid',lambda:0)
    monkeypatch.setattr(network.subprocess,'run',lambda args,**kwargs:changes.append(args))
    monkeypatch.setattr(network,'save_settings',lambda *args:settings.append(args))
    network.configure('fpga0','192.168.200.1','192.168.200.2',24)
    assert len(changes)==2
    assert changes[-1]==['nmcli','-w','15','device','reapply','fpga0']
    assert len(settings)==1
    assert (tmp_path/'build/voice_client/network_before_linux_fpga0.json').exists()


def test_probe_checks_firmware_using_only_read_commands(monkeypatch,deployment):
    _,expected=deployment
    replies=[struct.pack('<3I',0x4f545055,2,3),struct.pack('<3I',expected['image_bytes'],1,expected['firmware_id'])]
    class Socket:
        def __init__(self):self.ops=[];self.data=bytearray()
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def settimeout(self,value):pass
        def sendall(self,data):
            self.ops.append(struct.unpack('<4I',data)[0])
            payload=replies[len(self.ops)-1]
            self.data.extend(struct.pack('<2I',0,len(payload))+payload)
        def recv(self,count):
            count=min(count,3);result=bytes(self.data[:count]);del self.data[:count];return result
    sock=Socket()
    monkeypatch.setattr(client.socket,'create_connection',lambda *a,**k:sock)
    assert client.probe('192.168.200.2',expected)['model_ready']
    assert sock.ops==[8,24]


@pytest.mark.parametrize('state',[None,(1,0,42)])
def test_client_only_never_starts_jtag_recovery(monkeypatch,deployment,state):
    from tools.zu3eg import board_audio
    path,_=deployment
    class Link:
        def __init__(self,*args,**kwargs):pass
        def capabilities(self):return 2 if state else 0
        def request(self,*args):return struct.pack('<3I',*state)
        def close(self):pass
    monkeypatch.setattr(board_audio,'Ethernet',Link)
    monkeypatch.setattr(board_audio,'Jtag',lambda *a,**k:pytest.fail('started JTAG'))
    with pytest.raises(ConnectionError,match='Ethernet client'):
        board_audio.ensure_board_runtime(path,allow_recovery=False)
    assert not (path/'firmware').exists()


def test_client_only_loads_the_image_over_ethernet_after_matching_firmware_boot(monkeypatch,deployment):
    from tools.zu3eg import board_audio
    path,config=deployment
    writes=[];ops=[]
    class Link:
        def __init__(self,*args,**kwargs):pass
        def capabilities(self):return 2
        def request(self,op,address,size):
            ops.append(op)
            if op==24:return struct.pack('<3I',config['image_bytes'],0,config['firmware_id'])
            assert op==20 and address==config['image_bytes']
            return struct.pack('<3I',1,1280,500)
        def write(self,address,data):writes.append((address,bytes(data)))
        def close(self):pass
    monkeypatch.setattr(board_audio,'Ethernet',Link)
    monkeypatch.setattr(board_audio,'Jtag',lambda *a,**k:pytest.fail('started JTAG'))
    assert board_audio.ensure_board_runtime(path,allow_recovery=False)==config
    assert writes==[(board_audio.DDR_BASE,(path/'image.bin').read_bytes())]
    assert ops==[24,24,20]


def test_portable_ui_imports_without_posix_or_model_dependencies():
    code=r'''
import importlib.abc,sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.split('.')[0] in {'fcntl','termios','resource','torch','transformers'}:
            raise ImportError('Nonportable import: '+fullname)
sys.meta_path.insert(0,Guard())
from tools.zu3eg import voice_ui,voice_client
voice_client.check_runtime()
print('PORTABLE_OK')
'''
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stderr
    assert 'PORTABLE_OK' in result.stdout


def test_linux_installer_dry_run_makes_no_environment_or_network_changes(tmp_path):
    root=Path(__file__).resolve().parents[1]
    copied=tmp_path/'client with spaces'
    (copied/'tools/zu3eg').mkdir(parents=True)
    (copied/'build/zu3eg/lfm_board').mkdir(parents=True)
    shutil.copy2(root/'install.sh',copied/'install.sh')
    shutil.copy2(root/'tools/zu3eg/requirements-voice.txt',copied/'tools/zu3eg/requirements-voice.txt')
    (copied/'build/zu3eg/lfm_board/deployment.json').write_text('{}')
    (copied/'build/zu3eg/lfm_board/image.bin').write_bytes(b'test')
    result=subprocess.run(['bash',str(copied/'install.sh'),'--dry-run','--skip-system-packages',
                           '--skip-network','--python',sys.executable],
                          cwd=copied,capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert '--only-binary=:all:' in result.stdout
    assert 'no changes were made' in result.stdout
    assert not (copied/'.venv-voice').exists()


def test_requirement_markers_keep_legacy_numpy_and_select_python313_wheels():
    from packaging.requirements import Requirement
    root=Path(__file__).resolve().parents[1]
    requirements=[Requirement(line) for line in (root/'tools/zu3eg/requirements-voice.txt').read_text().splitlines()
                  if line.strip() and not line.startswith('#')]
    for version in ('3.10','3.11','3.12','3.13'):
        selected=[r for r in requirements if r.name=='numpy' and
                  (r.marker is None or r.marker.evaluate({'python_version':version}))]
        assert len(selected)==1
        assert str(selected[0].specifier)==('==2.2.6' if version=='3.13' else '==1.26.4')


def test_explicit_python_version_recreates_an_older_environment_in_dry_run(tmp_path):
    root=Path(__file__).resolve().parents[1]
    copied=tmp_path/'client with old environment'
    (copied/'tools/zu3eg').mkdir(parents=True)
    (copied/'build/zu3eg/lfm_board').mkdir(parents=True)
    (copied/'.venv-voice/bin').mkdir(parents=True)
    shutil.copy2(root/'install.sh',copied/'install.sh')
    shutil.copy2(root/'tools/zu3eg/requirements-voice.txt',copied/'tools/zu3eg/requirements-voice.txt')
    (copied/'build/zu3eg/lfm_board/deployment.json').write_text('{}')
    (copied/'build/zu3eg/lfm_board/image.bin').write_bytes(b'test')
    old='3.12' if sys.version_info[:2]!=(3,12) else '3.10'
    interpreter=copied/'.venv-voice/bin/python'
    interpreter.write_text('#!/bin/sh\ncase "$2" in *print*) echo '+old+';; *) exit 0;; esac\n')
    interpreter.chmod(0o755)
    keep=copied/'.venv-voice/preserved.txt';keep.write_text('keep this environment')
    result=subprocess.run(['bash',str(copied/'install.sh'),'--dry-run','--skip-system-packages',
                           '--skip-network','--python',sys.executable],cwd=copied,
                          capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert 'Would run: mv .venv-voice' in result.stdout
    assert f'{sys.executable} -m venv .venv-voice' in result.stdout
    assert keep.read_text()=='keep this environment'


def test_client_runner_forwards_ui_flags_and_enforces_client_mode(monkeypatch,deployment,tmp_path):
    from tools.zu3eg import voice_ui
    _,config=deployment
    seen=[]
    monkeypatch.setattr(client,'check_assets',lambda **kwargs:config)
    monkeypatch.setattr(client,'load_settings',lambda:dict(board_address='10.4.5.2'))
    monkeypatch.setattr(voice_ui,'main',lambda:seen.extend(sys.argv))
    monkeypatch.setattr(sys,'argv',['voice_client'])
    client.main(['--no-connect'])
    assert '--client-only' in seen and '--no-connect' in seen
    assert seen[seen.index('--address')+1]=='10.4.5.2'
