"""Prepare the local MYIR board and wired route for the voice launcher."""
from contextlib import contextmanager
import errno
import fcntl
import json
import os
import subprocess
import sys
import time

from opentpu import target

from .audio_matmul import TARGET, check_audio_board
from .boot_ethernet import boot
from .build_ethernet import DEFAULT_WORKSPACE
from .ethernet import Ethernet
from .jtag import ROOT, Jtag
from .program_board import measure_clock, program

ADDRESS = '172.16.142.169'
HOST_ADDRESS = '172.16.142.168'
DEFAULT_INTERFACE = 'enp45s0'
HARDWARE = ROOT / 'build/zu3eg/address_cache_20261105/hardware'
SETUP_LOG = ROOT / 'build/zu3eg/voice_ui_setup'


def command(*args, capture=False):
    return subprocess.run(args, check=True, text=True, capture_output=capture, timeout=15,
                          env={**os.environ, 'LC_ALL': 'C'}).stdout


def on_direct_route(interface):
    try:
        routes = json.loads(command('ip', '-j', 'route', 'get', ADDRESS, capture=True))
    except subprocess.CalledProcessError:
        return False
    return any(route.get('dev') == interface and route.get('prefsrc') == HOST_ADDRESS
               and not route.get('gateway') for route in routes)


def wired_connection(interface):
    # Monitor startup and NetworkManager can report ready before the PHY link
    # has finished renegotiating.
    for _ in range(12):
        details = command('nmcli', '-g', 'GENERAL.TYPE,WIRED-PROPERTIES.CARRIER,GENERAL.CONNECTION',
                          'device', 'show', interface, capture=True).split('\n')
        kind, carrier, connection = details[:3]
        if kind != 'ethernet':
            raise RuntimeError(f'{interface} is not a wired Ethernet interface.')
        if carrier == 'on':
            return connection
        time.sleep(.25)
    raise RuntimeError(f'No wired link on {interface}. Check the board power and Ethernet cable.')


def ensure_wired_route(interface):
    if on_direct_route(interface):
        return
    connection = wired_connection(interface)
    print(f'Setting up the FPGA Ethernet route on {interface}…', flush=True)
    if connection and connection != '--':
        command('nmcli', '-w', '8', 'device', 'modify', interface,
                '+ipv4.addresses', f'{HOST_ADDRESS}/24')
    else:
        name = f'opentpu-voice-{time.monotonic_ns()}'
        command('nmcli', '-w', '8', 'connection', 'add', 'save', 'no', 'type', 'ethernet',
                'ifname', interface, 'con-name', name, 'connection.autoconnect', 'no',
                'ipv4.method', 'manual', 'ipv4.addresses', f'{HOST_ADDRESS}/24',
                'ipv4.never-default', 'yes', 'ipv6.method', 'disabled')
        command('nmcli', '-w', '8', 'connection', 'up', 'id', name, 'ifname', interface)

    for _ in range(12):
        if on_direct_route(interface):
            return
        time.sleep(.25)
    raise RuntimeError(f'{interface} did not acquire the direct FPGA route from {HOST_ADDRESS}.')


def board_ready():
    """Check the direct monitor and guard locally owned accelerator sessions."""
    if command('ss', '-Htn', 'state', 'established', 'dst', f'{ADDRESS}:8020', capture=True).strip():
        raise RuntimeError('The FPGA already has a client. Close its other UI or demo first.')
    try:
        link = Ethernet(ADDRESS, connect_timeout=2, read_retries=0, read_idle_timeout=2)
    except (TimeoutError, ConnectionResetError):
        # The single-client monitor resets a new connection if a stale client
        # survived a link loss. The local socket check above protects live apps.
        return False
    except OSError as error:
        if error.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH):
            return False
        raise
    try:
        check_audio_board(link, target.config(TARGET))
    except ConnectionResetError:
        return False
    except OSError as error:
        raise RuntimeError('The FPGA port opened without a usable monitor response. '
                           'Close any other board client and retry.') from error
    finally:
        link.close()
    return True


def prepare_clock(link):
    # Only read PS registers before programming. Accessing the old fabric
    # window on a cold board can wedge its debugger.
    if link.words(0xfd070004)[0] & 7 != 1:
        raise RuntimeError('The board boot firmware must initialize DDR before openTPU can load.')
    rpll = link.words(0xff5e0030)[0]
    iopll = link.words(0xff5e0020)[0]
    desired = {0x13000: 0x01010802, 0x14800: 0x01010c02}.get(rpll)
    current = link.words(0xff5e00c0)[0]
    if desired is None or iopll != 0x15a00 or current not in (0x01010402, desired):
        raise RuntimeError('The board PS clocks differ from the verified audio configuration.')
    if current != desired:
        targets = link.command('targets')
        for core in range(4):
            if f'Cortex-A53 #{core} (Power On Reset)' in targets:
                continue
            link.command(f'targets -set -filter {{name == "Cortex-A53 #{core}"}}; '
                         'if {[catch {stop} message] && $message ne "Already stopped"} {error $message}')
        link.command('targets -set -filter {name == "PSU"}')
        link.write_word(0xff5e00c0, desired)
        if link.words(0xff5e00c0)[0] != desired:
            raise RuntimeError('The verified 100 MHz fabric input clock did not take effect.')


def restore_board():
    """Run the existing qualified programming and monitor boot procedures."""
    for required in (HARDWARE / 'opentpu_zu3eg.bit', HARDWARE / 'configuration.json',
                     DEFAULT_WORKSPACE / 'monitor/Debug/monitor.elf'):
        if not required.is_file():
            raise FileNotFoundError(f'Missing board setup file: {required}')
    if json.loads((HARDWARE / 'configuration.json').read_text())['target'] != TARGET:
        raise RuntimeError(f'The retained bitstream is not the audio target {TARGET}.')
    try:
        link = Jtag(SETUP_LOG / 'program')
    except RuntimeError as error:
        raise RuntimeError('JTAG could not reach the processor. Check the board power and USB JTAG '
                           f'cable. If it is powered, power-cycle it. Log: {SETUP_LOG / "program/jtag.log"}') from error
    try:
        prepare_clock(link)
        result = program(link, HARDWARE)
        result['clock_measurement'] = measure_clock(link, 200, target.config(TARGET))
        (link.out / 'program_result.json').write_text(json.dumps(result, indent=2) + '\n')
        boot(link, DEFAULT_WORKSPACE, reset_apu=True)
    finally:
        link.close()


def reload_board():
    # Bound the whole recovery, including a debugger that hangs on startup.
    try:
        subprocess.run([sys.executable, '-u', '-c',
                        'from tools.zu3eg.voice_setup import restore_board; restore_board()'],
                       cwd=ROOT, check=True, timeout=120)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f'Board setup timed out. Power-cycle the board and retry. Logs: {SETUP_LOG}') from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f'Board setup failed. See the error above and logs in {SETUP_LOG}.') from error


@contextmanager
def local_board_session():
    SETUP_LOG.mkdir(parents=True, exist_ok=True)
    with (SETUP_LOG / 'voice.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('A local voice UI is already starting or running.') from error
        interface = os.environ.get('OPENTPU_VOICE_IFACE', DEFAULT_INTERFACE)
        ensure_wired_route(interface)
        if not board_ready():
            wired_connection(interface)
            time.sleep(.5)
            if not board_ready():
                print('FPGA Ethernet service unavailable. Restoring the verified board image…', flush=True)
                reload_board()
                ensure_wired_route(interface)
                for _ in range(4):
                    if board_ready():
                        break
                    time.sleep(.5)
                else:
                    raise RuntimeError(f'The board started but {ADDRESS}:8020 is still unreachable on '
                                       f'{interface}. Check the direct Ethernet cable.')
        print(f'FPGA ready at {ADDRESS}:8020.', flush=True)
        yield
