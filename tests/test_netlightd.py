import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import netlightd


def _net(channels, values):
    n = netlightd.Net({"name": "n", "mac": "BE:00:00:00:00:01",
                       "offset": 0, "channels": channels})
    n.desired = list(values)
    return n


def test_rgb_only_net_derives_brightness_from_colour():
    n = _net(["R", "G", "B"], [128, 0, 0])
    cmds = n.commands()
    assert cmds[0] == netlightd.power(True)
    assert cmds[1] == netlightd.solid_color(128, 0, 0, 502)


def test_rgb_only_net_black_is_off():
    n = _net(["R", "G", "B"], [0, 0, 0])
    assert n.commands() == [netlightd.power(False)]


def test_rgb_only_net_white_is_full_brightness():
    n = _net(["R", "G", "B"], [255, 255, 255])
    assert n.commands()[1] == netlightd.solid_color(255, 255, 255, 1000)


def test_six_channel_net_still_uses_brightness_node():
    n = _net(["R", "G", "B", "brightness", "mode", "speed"], [255, 0, 0, 0, 0, 0])
    assert n.commands() == [netlightd.power(False)]


def test_frame_checksum():
    f = netlightd.frame(0x02, bytes([1]))
    assert f[-1] == sum(f[:-1]) & 0xFF


class _FakeClient:
    """Stand-in for bleak's BleakClient; records connect/disconnect calls."""

    def __init__(self, mac, fail=False):
        self.mac = mac
        self.fail = fail
        self.is_connected = False
        self.disconnected = False

    async def connect(self):
        if self.fail:
            raise RuntimeError("connect failed")
        self.is_connected = True

    async def disconnect(self):
        self.disconnected = True
        self.is_connected = False


def test_ensure_connected_releases_stale_client(monkeypatch):
    stale = _FakeClient("BE:00:00:00:00:01")
    stale.is_connected = False
    n = _net(["R", "G", "B"], [0, 0, 0])
    n.client = stale
    created = []

    def factory(mac, **kwargs):
        c = _FakeClient(mac)
        created.append(c)
        return c

    monkeypatch.setattr(netlightd, "BleakClient", factory)

    assert asyncio.run(n.ensure_connected()) is True
    assert stale.disconnected is True  # old client's D-Bus link released
    assert n.client is created[0]
    assert n.client.is_connected is True


def test_ensure_connected_releases_client_when_connect_fails(monkeypatch):
    created = []

    def factory(mac, **kwargs):
        c = _FakeClient(mac, fail=True)
        created.append(c)
        return c

    monkeypatch.setattr(netlightd, "BleakClient", factory)
    n = _net(["R", "G", "B"], [0, 0, 0])

    with pytest.raises(RuntimeError):
        asyncio.run(n.ensure_connected())

    assert created[0].disconnected is True  # failed client's bus released
    assert n.client is None


def test_ensure_connected_pins_the_configured_adapter(monkeypatch):
    n = _net(["R", "G", "B"], [0, 0, 0])
    n.adapter = "hci1"
    seen = {}

    def factory(mac, **kwargs):
        seen.update(kwargs)
        return _FakeClient(mac)

    monkeypatch.setattr(netlightd, "BleakClient", factory)
    assert asyncio.run(n.ensure_connected()) is True
    assert seen == {"bluez": {"adapter": "hci1"}}


def test_ensure_connected_without_an_adapter_passes_no_bluez_args(monkeypatch):
    n = _net(["R", "G", "B"], [0, 0, 0])
    assert n.adapter is None
    seen = {}

    def factory(mac, **kwargs):
        seen.update(kwargs)
        return _FakeClient(mac)

    monkeypatch.setattr(netlightd, "BleakClient", factory)
    asyncio.run(n.ensure_connected())
    assert seen == {}


class _Done:
    returncode = 0
    stderr = ""


def _guard(monkeypatch, **kw):
    calls = []
    monkeypatch.setattr(netlightd.subprocess, "run",
                        lambda cmd, **kwargs: calls.append(cmd) or _Done())
    kw.setdefault("log", lambda msg: None)
    return netlightd.AdapterGuard("hci1", command=["hciconfig", "hci1", "reset"], **kw), calls


def test_guard_resets_the_adapter_after_consecutive_failures(monkeypatch):
    g, calls = _guard(monkeypatch, after=3)
    for _ in range(3):
        g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is True
    assert calls == [["hciconfig", "hci1", "reset"]]


def test_guard_waits_for_the_threshold(monkeypatch):
    g, calls = _guard(monkeypatch, after=3)
    g.note_failure()
    g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is False
    assert calls == []


def test_guard_respects_the_cooldown(monkeypatch):
    g, calls = _guard(monkeypatch, after=1, cooldown=10_000.0)
    g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is True
    g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is False
    assert len(calls) == 1


def test_guard_success_clears_the_failure_streak(monkeypatch):
    g, calls = _guard(monkeypatch, after=2)
    g.note_failure()
    g.note_success()
    g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is False


def test_guard_is_disabled_without_an_adapter(monkeypatch):
    g, calls = _guard(monkeypatch, after=1)
    g.adapter = None
    g.command = None
    g.note_failure()
    assert asyncio.run(g.maybe_reset([])) is False
    assert calls == []
