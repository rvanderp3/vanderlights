#!/usr/bin/env python3
"""wled_proxy - serve the WLED web UI and translate its JSON API to DDP.

Architecture:
   Browser -> WLED web UI (served from WLED repo's wled00/data) -> wled_proxy
             -> DDP/UDP -> netlightd (DDP->BLE bridge) -> M181 net lights

This doesn't run WLED firmware on an ESP.  It *speaks the WLED JSON API* and
the `/ws` WebSocket (both JSON in current WLED) so the stock WLED web UI works
unchanged, but every "light" command it receives is turned into one DDP packet
for netlightd, which drives the real BLE net lights.

One panel controls ALL configured nets: each net's declared DDP channels get
the panel's colour (and, for nets that declare a ``brightness`` channel,
its brightness).

Endpoints implemented (all the main control panel needs):
  HTTP:  /  /json/si /json/state /json/info /json/effects /json/fxdata
         /json/palettes /json/palx /json/live /json/nodes /json/cfg
         /version /uptime /freeheap /presets.json /liveview (/liveview2D)
         + any static asset under the WLED data dir
  WS:    /ws  (JSON state/info on connect; applies JSON commands; live 'L' frames)

Stdlib-only (no pip dependencies).

Usage:
  wled_proxy.py --data /home/orangepi/WLED_34E/wled00/data
  wled_proxy.py --host 0.0.0.0 --port 8888 --data DIR --target 127.0.0.1:4048
"""
import argparse
import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import socket
import struct
import sys
import time

# ---------------------------------------------------------------------------
# Config: nets + DDP target
# ---------------------------------------------------------------------------

# Built-in scene presets (same mapping as netlightd.py). mode 0 = solid colour;
# modes 1..58 are built-in scenes. Only these are named; the rest are generic.
SCENES = {
    8: "Blue with Pink Sparkle",
    17: "Fireworks",
    18: "Xmas",
    20: "Halloween",
    39: "July 4th",
    40: "Red Gold",
    41: "Blue White Dissolve",
    46: "Valentine",
    47: "St. Patrick",
    48: "May Day",
    50: "Candy Cane",
    54: "Snow Day",
    56: "Blue Sparkle",
    57: "White Sparkle",
}
MODE_MAX = 58          # scene slots 1..58, plus 0 = solid
LED_COUNT = 600        # each M181 net is a 30x20 = 600 LED curtain
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

DEFAULT_CHANNELS = ["R", "G", "B", "brightness", "mode", "speed"]


def load_nets(config_path):
    """Return [{name, offset, channels}] plus the bridge port/interval."""
    with open(config_path) as f:
        cfg = json.load(f)
    nets = []
    for n in cfg.get("nets", []):
        nets.append({
            "name": n["name"],
            "offset": int(n.get("offset", 0)),
            "channels": list(n.get("channels", DEFAULT_CHANNELS)),
        })
    return nets, cfg.get("port", 4048), cfg.get("interval", 0.2)


# ---------------------------------------------------------------------------
# Panel model (what the WLED UI edits)
# ---------------------------------------------------------------------------

class Panel:
    def __init__(self):
        self.on = True
        self.bri = 128
        self.fx = 0            # 0 = solid colour, 1..58 = scene
        self.col = [255, 255, 255]   # [r, g, b]

    # -- JSON serialization (mirrors WLED serializeState / serializeSegment) --
    def state_json(self, include_all=False):
        s = {
            "on": self.on,
            "bri": self.bri,
            "transition": 0,
            "bs": 0,
            "ps": -1,
            "pl": -1,
            "ledmap": 0,
            "nl": {"on": False, "dur": 60, "mode": 0, "tbri": self.bri, "rem": -1, "fade": False},
            "udpn": {"send": False, "recv": False, "sgrp": 1, "rgrp": 1},
            "lor": 0,
            "mainseg": 0,
            "seg": [self._segment_json(0)],
        }
        return s

    def _segment_json(self, idx):
        return {
            "id": idx,
            "start": 0,
            "stop": LED_COUNT,
            "len": LED_COUNT,
            "grp": 1,
            "spc": 0,
            "of": 0,
            "on": self.on,
            "frz": False,
            "bri": self.bri,
            "cct": 0,
            "set": 0,
            "lc": 1,
            "n": "",
            "col": [list(self.col), [0, 0, 0], [0, 0, 0]],
            "fx": self.fx,
            "sx": 128,
            "ix": 128,
            "pal": 0,
            "c1": 0,
            "c2": 0,
            "c3": 0,
            "sel": True,
            "rev": False,
            "mi": False,
            "rY": False,
            "mY": False,
            "startY": 0,
            "stopY": 1,
            "tp": False,
            "m12": 0,
            "bm": 0,
            "si": 0,
            "sxr": 0,
        }

    # -- apply a WLED state patch; returns True if anything changed -------
    def apply(self, obj):
        if not isinstance(obj, dict):
            return False
        changed = False
        if isinstance(obj.get("on"), bool) and obj["on"] != self.on:
            self.on = obj["on"]
            changed = True
        if isinstance(obj.get("bri"), (int, float)):
            v = max(0, min(255, int(obj["bri"])))
            if v != self.bri:
                self.bri = v
                changed = True
        if "seg" in obj:
            changed = self._apply_segments(obj["seg"]) or changed
        return changed

    def _apply_segments(self, segs):
        if isinstance(segs, dict):
            segs = [segs]
        if not isinstance(segs, list):
            return False
        seg = segs[0] if segs else {}
        if not isinstance(seg, dict):
            return False
        changed = False
        if isinstance(seg.get("on"), bool) and seg["on"] != self.on:
            self.on = seg["on"]
            changed = True
        if isinstance(seg.get("bri"), (int, float)):
            v = max(0, min(255, int(seg["bri"])))
            if v != self.bri:
                self.bri = v
                changed = True
        if isinstance(seg.get("fx"), (int, float)):
            v = max(0, min(MODE_MAX, int(seg["fx"])))
            if v != self.fx:
                self.fx = v
                changed = True
        col = seg.get("col")
        if isinstance(col, list) and col and isinstance(col[0], list) and len(col[0]) >= 3:
            newcol = [int(x) & 0xFF for x in col[0][:3]]
            if newcol != self.col:
                self.col = newcol
                changed = True
        return changed


# ---------------------------------------------------------------------------
# Info JSON (mirrors WLED serializeInfo, trimmed to what the UI touches)
# ---------------------------------------------------------------------------

def info_json(panel, ws_count=0):
    return {
        "ver": "wled_proxy 0.1",
        "vid": 2607201,
        "cn": "Proxy",
        "release": "0.1.0",
        "repo": "vanderlights",
        "leds": {
            "count": LED_COUNT,
            "pwr": 0,
            "fps": 0,
            "maxpwr": 0,
            "maxseg": 1,
            "bootps": -1,
            "segcount": 1,
            "lc": 1,
            "rgbw": False,
            "wv": 0,
            "cct": 0,
        },
        "str": False,
        "name": "Net Lights",
        "udpport": 4048,
        "simplifiedui": False,
        "live": False,
        "liveseg": -1,
        "lm": "DDP",
        "lip": "",
        "ws": ws_count,
        "fxcount": MODE_MAX + 1,
        "palcount": 1,
        "cpalcount": 0,
        "umpalcount": 0,
        "cpalmax": 40,
        "maps": [],
        "wifi": {"bssid": "00:00:00:00:00:00", "rssi": -45, "signal": 100,
                 "channel": 1, "band": "2.4GHz", "ap": False},
        "fs": {"u": 0, "t": 1024, "pmt": 0},
        "ndc": -1,
        "arch": "esp32",
        "core": "3.x",
        "clock": 240,
        "flash": 16,
        "freeheap": 200000,
        "uptime": int(time.time()),
        "time": time.strftime("%H:%M:%S"),
        "opt": 1,
        "brand": "vanderlights",
        "product": "Net Lights",
        "mac": "80:00:00:00:00:01",
        "ip": "192.168.0.28",
    }


def effects_json():
    e = {"0": "Solid"}
    for n in range(1, MODE_MAX + 1):
        if n in SCENES:
            e[str(n)] = SCENES[n]
        else:
            e[str(n)] = f"Scene {n}"
    return e


# ---------------------------------------------------------------------------
# DDP -> netlightd
# ---------------------------------------------------------------------------

def build_ddp_packet(panel, nets):
    """One DDP packet. Each net's declared channels (R G B [brightness] [mode]
    [speed]) are written at its own offset, so the packet matches whatever
    channel layout netlightd is configured with. A net with no ``brightness``
    channel carries its brightness in the colour itself."""
    def chan_val(net, name):
        if name in ("R", "G", "B"):
            base = panel.col["RGB".index(name)]
            if "brightness" not in net["channels"]:
                base = round(base * (panel.bri if panel.on else 0) / 255)
            return base & 0xFF
        if name == "brightness":
            return panel.bri if panel.on else 0
        if name == "mode":
            return panel.fx
        if name == "speed":
            return 0
        return 0
    max_end = max((net["offset"] + len(net["channels"])) for net in nets) or 1
    uni = bytearray(max_end)
    for net in nets:
        for i, ch in enumerate(net["channels"]):
            uni[net["offset"] + i] = chan_val(net, ch) & 0xFF
    payload = bytes(uni)
    hdr = bytes([0xA0, 0x00, 0x00, 0x00]) + struct.pack(">I", 0) + struct.pack(">H", len(payload))
    return hdr + payload


class DdpSender:
    def __init__(self, host, port, nets):
        self.host = host
        self.port = port
        self.nets = nets
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._last = None

    @staticmethod
    def _sig(panel):
        return (panel.on, panel.bri, panel.fx, tuple(panel.col))

    def prime(self, panel):
        """Remember the panel's state without sending it.

        Called at startup so a proxy (re)start never asserts a panel state
        over xLights; the nets are only driven once the panel actually
        changes.
        """
        self._last = self._sig(panel)

    def send(self, panel):
        """Send the panel state, but only if it changed since the last send.

        The periodic heartbeat calls this; skipping an unchanged state keeps
        the proxy from re-asserting its panel over xLights while a sequence
        plays.
        """
        sig = self._sig(panel)
        if sig == self._last:
            return False
        pkt = build_ddp_packet(panel, self.nets)
        try:
            self.sock.sendto(pkt, (self.host, self.port))
        except OSError:
            return False
        self._last = sig
        return True

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

MIME = {
    ".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".ico": "image/x-icon",
    ".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg",
    ".gif": "image/gif", ".woff": "font/woff", ".woff2": "font/woff2",
    ".ttf": "font/ttf", ".wav": "audio/wav", ".mp3": "audio/mpeg",
}


def content_type(path):
    ext = os.path.splitext(path)[1].lower()
    return MIME.get(ext, "application/octet-stream")


def http_response(status, reason, content, ctype="text/plain; charset=utf-8",
                  extra=None):
    if isinstance(content, str):
        body = content.encode("utf-8")
    else:
        body = content
    headers = [
        f"HTTP/1.1 {status} {reason}",
        "Connection: close",
        f"Content-Type: {ctype}",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-cache",
    ]
    if extra:
        headers.extend(extra)
    return ("\r\n".join(headers) + "\r\n\r\n").encode() + body


def json_response(obj, status=200):
    return http_response(status, "OK", json.dumps(obj), "application/json; charset=utf-8")


# ---------------------------------------------------------------------------
# WebSocket (RFC6455) codec - server side
# ---------------------------------------------------------------------------

def ws_accept(key):
    digest = hashlib.sha1((key + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def ws_encode(opcode, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    n = len(payload)
    out = bytearray([0x80 | opcode])
    if n < 126:
        out.append(0x00 | n)
    elif n < 65536:
        out.append(0x00 | 126)
        out += struct.pack(">H", n)
    else:
        out.append(0x00 | 127)
        out += struct.pack(">Q", n)
    out += payload
    return bytes(out)


async def ws_read(reader):
    """Wait for one frame; return (opcode, payload) or None on EOF/bad."""
    try:
        b1b2 = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    b1, b2 = b1b2[0], b1b2[1]
    opcode = b1 & 0x0F
    mlen = b2 & 0x7F
    if mlen == 126:
        try:
            mlen = struct.unpack(">H", await reader.readexactly(2))[0]
        except asyncio.IncompleteReadError:
            return None
    elif mlen == 127:
        try:
            mlen = struct.unpack(">Q", await reader.readexactly(8))[0]
        except asyncio.IncompleteReadError:
            return None
    mask = b2 & 0x80
    if mask:
        try:
            mask_key = await reader.readexactly(4)
        except asyncio.IncompleteReadError:
            return None
    else:
        mask_key = None
    try:
        payload = await reader.readexactly(mlen)
    except asyncio.IncompleteReadError:
        return None
    if mask_key:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------

class WledProxyServer:
    def __init__(self, data_dir, ddp, panel):
        self.data_dir = data_dir
        self.ddp = ddp
        self.panel = panel
        self.clients = set()          # set of asyncio.Writer
        self._lock = asyncio.Lock()

    # -- client registry / broadcast --------------------------------------
    async def add_client(self, writer):
        async with self._lock:
            self.clients.add(writer)

    async def remove_client(self, writer):
        async with self._lock:
            self.clients.discard(writer)

    async def broadcast(self, text):
        async with self._lock:
            targets = list(self.clients)
        data = ws_encode(0x1, text)
        for w in targets:
            try:
                w.write(data)
                await w.drain()
            except (ConnectionError, OSError):
                pass

    def state_info(self):
        return json.dumps({"state": self.panel.state_json(), "info": info_json(self.panel, ws_count=len(self.clients))})

    # -- main connection entry ---------------------------------------------
    async def handle(self, reader, writer):
        try:
            req = await self._read_http_request(reader)
            if req is None:
                return
            method, path, headers, body = req
            if path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
                await self._ws_connection(reader, writer, headers)
            else:
                resp = self._http_route(method, path, headers, body)
                writer.write(resp)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _read_http_request(self, reader):
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = await reader.read(8192)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > 1_000_000:
                return None
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        try:
            parts = lines[0].decode(errors="replace").split()
            if len(parts) < 2:
                return None
            method, target = parts[0], parts[1]
        except Exception:
            return None
        path = target.split("?", 1)[0]
        headers = {}
        for line in lines[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.decode().lower()] = v.strip().decode(errors="replace")
        clen = int(headers.get("content-length", "0") or 0)
        body = rest
        while len(body) < clen:
            chunk = await reader.read(clen - len(body))
            if not chunk:
                break
            body += chunk
        return method, path, headers, body[:clen]

    # -- HTTP routing -------------------------------------------------------
    def _http_route(self, method, path, headers, body):
        if path.startswith("/json/"):
            return self._json_route(path[6:], method, body)
        if path == "/json":
            if method == "POST":
                return self._apply_post(body)
            return json_response({"state": self.panel.state_json(),
                                  "info": info_json(self.panel, ws_count=len(self.clients))})
        if path in ("/", "/index.htm", "/index.html"):
            return self._serve_file("index.htm", "text/html; charset=utf-8")
        if path in ("/liveview", "/liveview2D"):
            return self._serve_file("liveview.htm", "text/html; charset=utf-8")
        if path == "/version":
            return http_response(200, "OK", "2607201")
        if path == "/uptime":
            return http_response(200, "OK", str(int(time.time())))
        if path == "/freeheap":
            return http_response(200, "OK", "150000")
        if path == "/presets.json" or path == "/presets":
            return json_response({"0": {}})
        if path == "/reset":
            return http_response(200, "OK", "WLED web UI will not reset (proxy)")
        if path == "/skin.css":
            return http_response(200, "OK", "", "text/css; charset=utf-8")
        if path == "/holidays.json":
            return json_response([])
        # static asset (or another .htm page from the data dir)
        return self._serve_file(path.lstrip("/"), None)

    def _json_route(self, sub, method, body):
        target = "all"
        if "state" in sub:
            target = "state"
        elif "info" in sub:
            target = "info"
        elif "si" in sub:
            target = "state_info"
        elif "eff" in sub:
            target = "effects"
        elif "fxda" in sub:
            target = "fxdata"
        elif "palx" in sub:
            target = "palx"
        elif "pallets" in sub or "palettes" in sub:
            target = "palettes"
        elif "nodes" in sub:
            target = "nodes"
        elif "net" in sub:
            target = "networks"
        elif "cfg" in sub:
            target = "cfg"
        elif "live" in sub:
            target = "live"

        if target == "state":
            if method == "POST":
                return self._apply_post(body)
            return json_response(self.panel.state_json())
        if target == "info":
            if method == "POST":
                return self._apply_post(body)
            return json_response(info_json(self.panel, ws_count=len(self.clients)))
            return json_response(info_json(self.panel, ws_count=len(self.clients)))
        if target == "state_info":
            if method == "POST":
                return self._apply_post(body)
            return json_response({"state": self.panel.state_json(),
                                  "info": info_json(self.panel, ws_count=len(self.clients))})
        if target == "effects":
            return json_response(effects_json())
        if target == "fxdata":
            return json_response([])
        if target == "palettes":
            return json_response({"0": "Default"})
        if target == "palx":
            return json_response({"m": 0, "p": {}})
        if target == "nodes":
            return json_response([])
        if target == "networks":
            return json_response({"networks": []})
        if target == "cfg":
            if method == "POST":
                return json_response({"ok": True})
            return json_response({"pin": [], "network": {}, "canv": 1})
        if target == "live":
            col = [int(x) for x in self.panel.col]
            if self.panel.on and self.panel.bri > 0:
                led = "#%02x%02x%02x" % tuple(col)
            else:
                led = "#000000"
            return json_response({"leds": [led] * LED_COUNT})
        return json_response({"success": True})

    def _apply_post(self, body):
        try:
            obj = json.loads(body or b"{}")
        except Exception:
            obj = {}
        if isinstance(obj, dict):
            resp = self._apply_state(obj)
            if resp is not None:
                return resp
        return json_response({"success": True})

    def _apply_state(self, obj):
        if self.panel.apply(obj):
            self.ddp.send(self.panel)
        if obj.get("v"):
            # verbose -> give the caller the full new state
            return {"state": self.panel.state_json(),
                    "info": info_json(self.panel, ws_count=len(self.clients))}
        return None

    # The WLED UI builds its WebSocket URL as ws://<hostname>/ws, which drops
    # the port (correct for an ESP on :80, wrong for this proxy on :8888).
    # Patch the two JS files at serve time so the WS goes to location.host
    # (hostname + port); the files on disk stay untouched. The only
    # location.hostname uses in these files are the two WS URL builders.
    def _serve_file(self, rel, forced_type=None):
        # strip query bits already handled; rel is the path
        safe = rel.replace("..", "")
        full = os.path.join(self.data_dir, safe)
        if not os.path.isfile(full):
            return http_response(404, "Not Found", "404 Not Found\n")
        ctype = forced_type or content_type(full)
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            return http_response(500, "Server Error", "read error\n")
        if safe in ("index.js", "common.js"):
            data = data.replace(b"window.location.hostname", b"window.location.host")
        return http_response(200, "OK", data, ctype)

    # -- WebSocket ----------------------------------------------------------
    async def _ws_connection(self, reader, writer, headers):
        key = headers.get("sec-websocket-key", "")
        if not key:
            writer.write(http_response(400, "Bad Request", "no ws key\n"))
            await writer.drain()
            return
        accept = ws_accept(key)
        hdr = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        writer.write(hdr.encode())
        await writer.drain()
        await self.add_client(writer)

        # initial state so the UI paints immediately
        writer.write(ws_encode(0x1, self.state_info()))
        await writer.drain()

        lv_task = None
        try:
            while True:
                frame = await ws_read(reader)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:   # close
                    break
                if opcode == 0x9:   # ping
                    writer.write(ws_encode(0xA, payload))
                    await writer.drain()
                    continue
                if opcode == 0x1:   # text
                    lv_task = await self._ws_text(writer, payload, lv_task)
                # binary: ignore (client only receives binary from us)
        finally:
            if lv_task:
                lv_task.cancel()
            await self.remove_client(writer)

    async def _ws_text(self, writer, payload, lv_task):
        text = payload.decode("utf-8", "replace").strip()
        if not text:
            return lv_task
        try:
            obj = json.loads(text)
        except Exception:
            return lv_task
        if not isinstance(obj, dict):
            return lv_task
        if "lv" in obj:
            if bool(obj["lv"]) and lv_task is None:
                lv_task = asyncio.create_task(self._live_loop(writer))
            elif not bool(obj["lv"]) and lv_task is not None:
                lv_task.cancel()
                lv_task = None
            return lv_task
        if obj.get("v"):
            if self.panel.apply(obj):
                self.ddp.send(self.panel)
            await self.broadcast(self.state_info())
            writer.write(ws_encode(0x1, self.state_info()))
            await writer.drain()
            return lv_task
        if not obj:
            return lv_task
        if self.panel.apply(obj):
            self.ddp.send(self.panel)
            # broadcast the new state to every client (keeps multiple tabs in sync)
            await self.broadcast(self.state_info())
        return lv_task

    async def _live_loop(self, writer):
        """Push binary 'L' frames (1D, 600 LEDs) so the live view draws."""
        try:
            while True:
                col = [int(x) for x in self.panel.col]
                led = bytes(col) if (self.panel.on and self.panel.bri > 0) else b"\x00\x00\x00"
                frame = ws_encode(0x2, b"L\x01" + led * LED_COUNT)
                writer.write(frame)
                await writer.drain()
                await asyncio.sleep(0.05)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass


# ---------------------------------------------------------------------------
# https request -> bridging task
# ---------------------------------------------------------------------------

async def heartbeat_loop(server, interval):
    while True:
        await asyncio.sleep(interval)
        # Periodically resend so netlightd's per-net state stays "fresh" and
        # its own 20s BLE heartbeat is unaffected. (No-op if unchanged.)
        server.ddp.send(server.panel)


async def run(host, port, data_dir, target_host, target_port, config_path,
              heartbeat_s):
    nets, bridge_port, interval = load_nets(config_path)
    panel = Panel()
    ddp = DdpSender(target_host, target_port or bridge_port, nets)
    server = WledProxyServer(data_dir, ddp, panel)

    # Remember the panel's startup state without sending it, so a proxy
    # restart never asserts a lit panel over xLights.
    ddp.prime(panel)

    stop = asyncio.Event()
    srv = await asyncio.start_server(server.handle, host, port)
    print(f"wled_proxy: serving {data_dir} on http://{host}:{port}", flush=True)
    print(f"  nets: {[n['name'] for n in nets]} -> DDP {target_host}:{target_port or bridge_port}", flush=True)
    print(f"  scenes: {', '.join(f'{k}:{v}' for k, v in SCENES.items())}", flush=True)

    hb = asyncio.create_task(heartbeat_loop(server, heartbeat_s))
    async with srv:
        await stop.wait()
    hb.cancel()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8888)
    ap.add_argument("--data", default="/home/orangepi/WLED_34E/wled00/data",
                    help="path to the WLED web UI (wled00/data)")
    ap.add_argument("--config", default="/home/orangepi/vanderlights/config.json")
    ap.add_argument("--target", default="127.0.0.1",
                    help="netlightd DDP listen address")
    ap.add_argument("--target-port", type=int, default=None,
                    help="netlightd DDP port (default: from config.json)")
    ap.add_argument("--heartbeat", type=float, default=10.0,
                    help="seconds between periodic DDP resends")
    args = ap.parse_args()
    try:
        asyncio.run(run(args.host, args.port, args.data, args.target,
                        args.target_port, args.config, args.heartbeat))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
