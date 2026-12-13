"""Launcher decisions without modifying the workstation or programming the board."""
import pytest

from tools.zu3eg import voice_setup as setup


@pytest.mark.parametrize('ready', [True, False])
def test_voice_launcher_recovers_only_when_needed(monkeypatch, tmp_path, ready):
    calls = []
    probes = iter([True] if ready else [False, False, False, True])
    monkeypatch.setattr(setup, 'SETUP_LOG', tmp_path)
    monkeypatch.setenv('OPENTPU_VOICE_IFACE', 'fpga0')
    monkeypatch.setattr(setup, 'ensure_wired_route', lambda name: calls.append(('route', name)))
    monkeypatch.setattr(setup, 'wired_connection', lambda name: calls.append(('carrier', name)))
    monkeypatch.setattr(setup, 'board_ready', lambda: next(probes))
    monkeypatch.setattr(setup, 'reload_board', lambda: calls.append(('reload', None)))
    monkeypatch.setattr(setup.time, 'sleep', lambda _: None)
    with setup.local_board_session():
        calls.append(('ui', None))
    expected = [('route', 'fpga0')]
    if not ready:
        expected += [('carrier', 'fpga0'), ('reload', None), ('route', 'fpga0')]
    assert calls == expected + [('ui', None)]


@pytest.mark.parametrize('connection', ['existing', ''])
def test_repair_preserves_an_active_profile_or_creates_a_temporary_one(monkeypatch, connection):
    calls = []
    routes = iter([False, False, True])
    monkeypatch.setattr(setup, 'on_direct_route', lambda _: next(routes))
    monkeypatch.setattr(setup, 'wired_connection', lambda _: connection)
    monkeypatch.setattr(setup, 'command', lambda *args: calls.append(args))
    monkeypatch.setattr(setup.time, 'sleep', lambda _: None)
    setup.ensure_wired_route('fpga0')
    if connection:
        assert calls == [('nmcli', '-w', '8', 'device', 'modify', 'fpga0',
                          '+ipv4.addresses', setup.HOST_ADDRESS+'/24')]
    else:
        assert 'save' in calls[0] and calls[0][calls[0].index('save') + 1] == 'no'
        assert calls[0][calls[0].index('ipv4.never-default') + 1] == 'yes'
        assert calls[1][-1] == 'fpga0' and 'up' in calls[1]


def test_live_connection_blocks_setup_before_the_probe(monkeypatch):
    monkeypatch.setattr(setup, 'command', lambda *args, **kwargs: 'active connection')
    monkeypatch.setattr(setup, 'Ethernet', lambda *args, **kwargs: pytest.fail('probed occupied board'))
    with pytest.raises(RuntimeError, match='already has a client'):
        setup.board_ready()


def test_stale_monitor_connection_can_be_recovered(monkeypatch):
    monkeypatch.setattr(setup, 'command', lambda *args, **kwargs: '')

    def reset(*args, **kwargs):
        raise ConnectionResetError('single-client monitor still holds a stale socket')

    monkeypatch.setattr(setup, 'Ethernet', reset)
    assert not setup.board_ready()


def test_unexpected_ps_clock_stops_before_any_board_write():
    class Link:
        def words(self, address):
            return [{0xfd070004: 1, 0xff5e0030: 0x14800, 0xff5e0020: 0x15a00,
                     0xff5e00c0: 0x01010502}[address]]

        def command(self, code):
            pytest.fail(f'changed processor state: {code}')

        def write_word(self, address, value):
            pytest.fail('wrote unverified PS clocks')

    with pytest.raises(RuntimeError, match='PS clocks differ'):
        setup.prepare_clock(Link())
