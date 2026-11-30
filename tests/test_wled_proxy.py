import asyncio
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wled_proxy


def _panel(col=(255, 255, 255), bri=255, on=True, fx=0):
    p = wled_proxy.Panel()
    p.col = list(col)
    p.bri = bri
    p.on = on
    p.fx = fx
    return p


def test_three_channel_packet_places_nets_at_their_offsets():
    nets = [{"offset": 0, "channels": ["R", "G", "B"]},
            {"offset": 3, "channels": ["R", "G", "B"]},
            {"offset": 6, "channels": ["R", "G", "B"]}]
    pkt = wled_proxy.build_ddp_packet(_panel(col=(255, 0, 0)), nets)
    assert struct.unpack(">I", pkt[4:8])[0] == 0          # DDP offset 0
    assert pkt[10:] == bytes([255, 0, 0] * 3)


def test_brightness_scales_colour_when_net_has_no_brightness_channel():
    nets = [{"offset": 0, "channels": ["R", "G", "B"]}]
    pkt = wled_proxy.build_ddp_packet(_panel(col=(255, 255, 255), bri=128), nets)
    assert pkt[10:] == bytes([128, 128, 128])


def test_off_sends_black():
    nets = [{"offset": 0, "channels": ["R", "G", "B"]}]
    pkt = wled_proxy.build_ddp_packet(_panel(col=(255, 0, 0), on=False), nets)
    assert pkt[10:] == bytes([0, 0, 0])


def test_six_channel_layout_still_uses_brightness_mode_speed():
    nets = [{"offset": 0, "channels": ["R", "G", "B", "brightness", "mode", "speed"]}]
    pkt = wled_proxy.build_ddp_packet(_panel(col=(255, 0, 0), bri=128, fx=33), nets)
    assert pkt[10:] == bytes([255, 0, 0, 128, 33, 0])


class _FakeSock:
    def __init__(self):
        self.sent = []

    def sendto(self, pkt, addr):
        self.sent.append(pkt)

    def close(self):
        pass


def test_sender_skips_unchanged_panel():
    d = wled_proxy.DdpSender("127.0.0.1", 4048,
                             [{"offset": 0, "channels": ["R", "G", "B"]}])
    d.sock = _FakeSock()
    p = _panel(col=(255, 0, 0))
    assert d.send(p) is True      # first send goes out
    assert d.send(p) is False     # unchanged -> no resend (must not fight xLights)
    assert len(d.sock.sent) == 1


def test_sender_sends_again_after_change():
    d = wled_proxy.DdpSender("127.0.0.1", 4048,
                             [{"offset": 0, "channels": ["R", "G", "B"]}])
    d.sock = _FakeSock()
    d.send(_panel(col=(255, 0, 0)))
    assert d.send(_panel(col=(0, 0, 255))) is True
    assert len(d.sock.sent) == 2


def test_prime_suppresses_until_the_panel_changes():
    d = wled_proxy.DdpSender("127.0.0.1", 4048,
                             [{"offset": 0, "channels": ["R", "G", "B"]}])
    d.sock = _FakeSock()
    p = _panel(col=(255, 0, 0))
    d.prime(p)
    assert d.send(p) is False                                  # startup state: don't assert
    assert d.send(_panel(col=(0, 0, 255))) is True             # a real change still sends
    assert len(d.sock.sent) == 1


def test_run_does_not_drive_the_nets_on_startup_or_heartbeat(monkeypatch, tmp_path):
    packets = []

    class _Sock:
        def sendto(self, pkt, addr):
            packets.append(pkt)

        def close(self):
            pass

    real_init = wled_proxy.DdpSender.__init__

    def _init(self, host, port, nets):
        real_init(self, host, port, nets)
        self.sock = _Sock()

    monkeypatch.setattr(wled_proxy.DdpSender, "__init__", _init)
    cfg = tmp_path / "config.json"
    cfg.write_text('{"nets": [{"name": "net1", "offset": 0, "channels": ["R", "G", "B"]}]}')

    async def _briefly():
        task = asyncio.create_task(wled_proxy.run(
            "127.0.0.1", 0, str(tmp_path), "127.0.0.1", 4048, str(cfg), 0.05))
        await asyncio.sleep(0.3)      # several heartbeat ticks
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_briefly())
    assert packets == []
