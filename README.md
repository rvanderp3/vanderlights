# vanderlights

Control **Hello Fairy** smart lights (ISSC BLE chip) from an Orange Pi.

Reverse-engineered the BLE protocol and built two tools:

- **`netlightd.py`** — a **DDP → BLE bridge**: xLights sends DDP over the LAN,
  the Pi turns it into BLE commands so each light is one controllable unit
  (colour, brightness, or a built-in scene).
- **`perled.py`** — **per-LED** control: push pictures, text, and images onto
  the 30×20 pixel grid.

The full protocol is documented in [PROTOCOL.md](PROTOCOL.md).

## The lights

Each unit is model **M181**, firmware **2.2.9**, a **30×20 = 600 LED** curtain
(column-major, `index = x*20 + y`). Per-pixel colour is **hue-only** (1 byte:
`hue/2` 0–179, `255` white, `254` off) — no per-pixel RGB/dimming.

## Setup

```sh
python3 -m venv venv
./venv/bin/pip install bleak pillow
```

`netlightd.py` only needs `bleak`; `perled.py` also needs `pillow`.

### Bridge as a service

```sh
sudo systemctl link "$PWD/netlightd.service"
sudo systemctl daemon-reload
sudo systemctl enable --now netlightd.service
```

### Adapter pin + self-reset

`config.json` sets `"adapter"` (here `"hci1"`, the onboard controller). Every
link is pinned to that controller, and `AdapterGuard` resets it
(`hciconfig <adapter> reset`) after `reset_after` consecutive connect failures,
so a wedged adapter recovers in seconds instead of staying dead — on 2026-12-05
it logged 9,533 timeouts over ~22 h and never came back on its own. The reset is
targeted, not a `bluetoothd` restart: on this Pi the Bluetooth dongle and the
Ethernet adapter share a USB hub, so a bluetoothd restart also drops the
network.

The daemon runs as `orangepi`, so the reset needs one passwordless sudo rule:

```
orangepi ALL=(root) NOPASSWD: /usr/bin/hciconfig hci1 reset
```

## netlightd — DDP bridge

Listens on UDP **`192.168.0.28:4048`** for DDP (as sent by xLights) and pushes
state changes to the lights. Each net uses 3 channels:

```
+0 R  +1 G  +2 B
```

- The net shows a **solid** colour. Brightness is derived from the colour:
  `V = max(R,G,B) / 255 * 1000`, so `(0,0,0)` turns the light off and a dimmer
  colour is a dimmer light (the sequence's palette brightness carries through).

`config.json` maps each net to a BT-MAC + DDP offset (`0/3/6`). Run `--list`,
`--scenes`, or `--probe MAC --color rrggbb` to inspect/test.

### Scenes later

Built-in scenes (mode 1–58) are **parked**. To bring them back, re-add a per-net
control node (a `mode` channel) that the sequence generator never writes — e.g. a
separate "control" model held at a fixed scene — and list `mode` in the net's
`channels`. Never let rhythmic effects write it.

## perled — per-LED pictures, text, images

Stop the bridge first so it releases the BLE link, then e.g.:

```sh
sudo systemctl stop netlightd
./venv/bin/python perled.py <MAC> --fill 0            # solid red
./venv/bin/python perled.py <MAC> --gradient          # rainbow gradient
./venv/bin/python perled.py <MAC> --checker           # checkerboard
./venv/bin/python perled.py <MAC> --text "HELLO"       # text as a picture
./venv/bin/python perled.py <MAC> --image logo.png     # an image (fit 30x20)
sudo systemctl start netlightd                        # resume bridge
```

Notes:

- Colours are **hue-only**, so fine image detail and photo gradients are lost —
  bold shapes and solid colours read best.
- Multi-frame **animations are unreliable** on the M181 (the firmware drops the
  BLE link partway through an animation upload). Static pictures are solid.

## Named scene presets

Set the `mode` channel to one of these (see `netlightd.py --scenes`):

| mode | scene | mode | scene |
|---|---|---|---|
| 8 | Blue with Pink Sparkle | 40 | Red Gold |
| 17 | Fireworks | 41 | Blue White Dissolve |
| 18 | Xmas | 46 | Valentine |
| 20 | Halloween | 47 | St. Patrick |
| 39 | July 4th | 48 | May Day |
| 50 | Candy Cane | 54 | Snow Day |
| 56 | Blue Sparkle | 57 | White Sparkle |

## xLights

Add a **DDP** output → `192.168.0.28:4048`, one universe, 12 channels used
(3 per net). Wire each net's model to `R,G,B` (1 node). The nets follow the
sequence's colour; brightness is derived from the colour.

## Files

| File | Purpose |
|------|---------|
| `netlightd.py` | DDP → BLE bridge (solid colour / scene per net) |
| `perled.py` | per-LED pictures, text, images |
| `ddptest.py` | send synthetic DDP test packets |
| `pixel_test.py` | low-level DIY-upload diagnostics |
| `config.json` | net → MAC / DDP-offset mapping |
| `netlightd.service` | systemd unit |
| `PROTOCOL.md` | the reverse-engineered protocol |
