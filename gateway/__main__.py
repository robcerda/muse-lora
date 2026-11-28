# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Run the gateway daemon.

Usage: python3 -m gateway [config.json] [--meshtastic] [--meshcore]

Config (JSON, path from the positional arg or ./gateway-config.json):
{
  "db": "/var/lib/lora-gateway/gw.db",
  "session_id": "<a UUID: the Muse side chat mesh prompts go to>",
  "wait_s": 600,
  "allowlist": {"meshtastic": ["!abcd1234"], "meshcore": ["<pubkey hex>"]},
  "meshtastic_port": "/dev/ttyUSB0",
  "meshcore_port": "/dev/ttyUSB1"
}

Which transports run:
- No flags: every transport that has a port in the config runs.
- --meshtastic and/or --meshcore: only the named transports run, even
  if the config has ports for both. Selecting a transport whose port
  is missing from the config is an error, not a silent skip.

The musegadget service must already be running and paired on this host;
this daemon is an unprivileged local client of it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback

from .daemon import REPLY_MAX_FRAMES, Gateway
from .muse_client import SubprocessMuseClient
from .store import Store
from .transports import MeshtasticTransport, MeshCoreTransport

TRANSPORTS = ("meshtastic", "meshcore")


def enabled_transports(cfg: dict, selected: set[str] | None) -> list[str]:
    """Resolve which transports to start.

    selected=None means no CLI flags were given: run whatever the
    config has ports for. Otherwise run exactly the selected set, and
    raise ValueError if a selected transport has no configured port.
    """
    configured = [name for name in TRANSPORTS if cfg.get(f"{name}_port")]
    if selected is None:
        return configured
    missing = [name for name in selected if name not in configured]
    if missing:
        raise ValueError(
            f"selected transport(s) {missing} have no port in the config")
    return [name for name in TRANSPORTS if name in selected]


def build_transports(cfg: dict, names: list[str]):
    transports = {}
    allow: set[str] = set()
    for name in names:
        port = cfg[f"{name}_port"]
        if name == "meshtastic":
            transports[name] = MeshtasticTransport(
                port,
                require_pki=cfg.get("meshtastic_require_pki", True),
                pubkeys=cfg.get("meshtastic_pubkeys", {}))
        else:
            mc = MeshCoreTransport(port)
            mc.start_sync()
            transports[name] = mc
        allow.update(cfg.get("allowlist", {}).get(name, []))
    return transports, allow


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="gateway",
        description="LoRa to Muse gateway daemon")
    p.add_argument("config", nargs="?", default="gateway-config.json",
                   help="path to the JSON config (default: gateway-config.json)")
    p.add_argument("--meshtastic", action="store_true",
                   help="run the Meshtastic transport (only)")
    p.add_argument("--meshcore", action="store_true",
                   help="run the MeshCore transport (only)")
    args = p.parse_args(argv)
    selected = {name for name in TRANSPORTS if getattr(args, name)} or None
    return args.config, selected


def main():
    path, selected = parse_args()
    with open(path) as fh:
        cfg = json.load(fh)
    try:
        names = enabled_transports(cfg, selected)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not names:
        print("error: no transports enabled (config has no ports, "
              "or the flags selected none)", file=sys.stderr)
        return 2
    try:
        muse = SubprocessMuseClient(cfg.get("session_id", ""),
                                    cfg.get("wait_s", 600))
    except ValueError as exc:
        print(f"error: config: {exc}", file=sys.stderr)
        return 2
    max_frames = cfg.get("reply_max_frames", REPLY_MAX_FRAMES)
    pacing = cfg.get("reply_pacing_s", 2.0)
    if not (isinstance(max_frames, int) and 1 <= max_frames <= 16):
        print("error: config: reply_max_frames must be an integer, 1 to 16",
              file=sys.stderr)
        return 2
    if not (isinstance(pacing, (int, float)) and 0 <= pacing <= 60):
        print("error: config: reply_pacing_s must be 0 to 60 seconds",
              file=sys.stderr)
        return 2
    transports, allow = build_transports(cfg, names)
    gw = Gateway(Store(cfg["db"]), muse, transports, allowlist=allow,
                 reply_hint=cfg.get("reply_hint"),
                 reply_max_frames=max_frames, reply_pacing_s=float(pacing))
    print(f"gateway up: transports={list(transports)} allowlist={len(allow)}",
          flush=True)
    while True:
        try:
            gw.run_once()
        except Exception:
            # Keep the loop alive: state is in SQLite, and a bug in one
            # pass should not drop the mesh until someone restarts it.
            traceback.print_exc()
        # Paced frames go out from run_once, so the loop wakes at least
        # as often as the pacing interval.
        time.sleep(min(1.0, pacing) if pacing > 0 else 1.0)


if __name__ == "__main__":
    sys.exit(main())
