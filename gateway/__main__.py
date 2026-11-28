# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Run the gateway daemon.

Config (JSON, path from argv[1] or ./gateway-config.json):
{
  "db": "/var/lib/lora-gateway/gw.db",
  "session_id": "lora-mesh",
  "wait_s": 600,
  "allowlist": {"meshtastic": ["!abcd1234"], "meshcore": ["<pubkey hex>"]},
  "meshtastic_port": "/dev/ttyUSB0",
  "meshcore_port": "/dev/ttyUSB1"
}

The musegadget service must already be running and paired on this host;
this daemon is an unprivileged local client of it.
"""
from __future__ import annotations

import json
import sys
import time

from .daemon import Gateway
from .muse_client import SubprocessMuseClient
from .store import Store
from .transports import MeshtasticTransport, MeshCoreTransport


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "gateway-config.json"
    cfg = json.load(open(path))
    transports = {}
    allow: set[str] = set()
    if cfg.get("meshtastic_port"):
        transports["meshtastic"] = MeshtasticTransport(cfg["meshtastic_port"])
        allow.update(cfg["allowlist"].get("meshtastic", []))
    if cfg.get("meshcore_port"):
        mc = MeshCoreTransport(cfg["meshcore_port"])
        mc.start_sync()
        transports["meshcore"] = mc
        allow.update(cfg["allowlist"].get("meshcore", []))
    gw = Gateway(Store(cfg["db"]),
                 SubprocessMuseClient(cfg.get("session_id", "lora-mesh"),
                                       cfg.get("wait_s", 600)),
                 transports, allowlist=allow)
    print(f"gateway up: transports={list(transports)} allowlist={len(allow)}")
    while True:
        gw.run_once()
        time.sleep(1.0)


if __name__ == "__main__":
    main()
