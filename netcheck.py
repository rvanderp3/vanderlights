#!/usr/bin/env python3
"""Report which Hello Fairy net lights are currently connected.

Reads the bridge config (default ``~/netlight/config.json``) and compares each
net's BLE MAC against the adapter's active LE connections (``hcitool con``).

Run it on the Pi (where the bridge and adapter live)::

    python3 netcheck.py                 # uses ~/netlight/config.json
    python3 netcheck.py --config PATH

Exit status is 0 when every configured net is connected, 1 when any is not, so
a cron job or the T3 scheduler can tell the two apart from the exit code alone.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

DEFAULT_CONFIG = os.path.expanduser("~/netlight/config.json")
MAC_RE = re.compile(r"([0-9A-F]{2}(?::[0-9A-F]{2}){5})")


def connected_macs() -> set[str]:
    """MACs with a live LE link on any adapter, from ``hcitool con``."""
    try:
        out = subprocess.run(
            ["hcitool", "con"], capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"could not run 'hcitool con': {e}", file=sys.stderr)
        sys.exit(2)
    return {m.upper() for m in MAC_RE.findall(out)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=DEFAULT_CONFIG,
                    help=f"bridge config (default: {DEFAULT_CONFIG})")
    args = ap.parse_args(argv)

    with open(os.path.expanduser(args.config)) as f:
        nets = json.load(f)["nets"]

    up = connected_macs()
    down: list[str] = []
    for n in nets:
        ok = n["mac"].upper() in up
        if not ok:
            down.append(n["name"])
        print(f"{n['name']:<6} {n['mac']:<18} {'UP' if ok else 'DOWN'}")

    summary = f"{len(nets) - len(down)}/{len(nets)} net lights up"
    if down:
        summary += f" - DOWN: {', '.join(down)}"
    print(summary)
    return 1 if down else 0


if __name__ == "__main__":
    raise SystemExit(main())
