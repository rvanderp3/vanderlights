import sys
from pathlib import Path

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
