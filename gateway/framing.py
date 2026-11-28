# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Chunking and reassembly for the C1 mesh framing protocol.

One protocol above both meshes. Every application text message, in either
direction, is split into frames that fit the smaller budget (MeshCore):

    C1|<msgid>|<part>/<total>|<chunk>     data frame
    A1|<msgid>                            ACK: message fully reassembled
    N1|<msgid>|<i,j,k>                    NACK: parts still missing

msgid is 6 chars of base36, unique per sender per day is plenty at mesh
volumes; the gateway dedupes on (sender, msgid) anyway.
"""
from __future__ import annotations

import hashlib
import re
import time

MAX_FRAME = 150          # chars on the wire, header included
_CHUNK = 132             # payload chars per frame after the header
_FRAME_RE = re.compile(r"^C1\|([0-9a-z]{1,8})\|(\d{1,3})/(\d{1,3})\|(.*)$", re.S)
_ACK_RE = re.compile(r"^A1\|([0-9a-z]{1,8})$")
_NACK_RE = re.compile(r"^N1\|([0-9a-z]{1,8})\|([0-9,]+)$")


def new_msgid(sender: str, text: str, counter: int) -> str:
    h = hashlib.sha256(f"{sender}|{counter}|{time.time_ns()}|{text[:64]}".encode())
    n = int.from_bytes(h.digest()[:4], "big")
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = chars[r] + out
    return (out or "0")[-6:].rjust(6, "0")


def chunk_message(msgid: str, text: str) -> list[str]:
    parts = [text[i:i + _CHUNK] for i in range(0, len(text), _CHUNK)] or [""]
    total = len(parts)
    frames = [f"C1|{msgid}|{i + 1}/{total}|{p}" for i, p in enumerate(parts)]
    assert all(len(f) <= MAX_FRAME + 8 for f in frames), "frame budget blown"
    return frames


def ack_frame(msgid: str) -> str:
    return f"A1|{msgid}"


def parse_frame(frame: str):
    """Return ('data', msgid, idx, total, chunk) | ('ack', msgid) |
    ('nack', msgid, [idx...]) | None for non-protocol text."""
    m = _FRAME_RE.match(frame)
    if m:
        return ("data", m.group(1), int(m.group(2)), int(m.group(3)), m.group(4))
    m = _ACK_RE.match(frame)
    if m:
        return ("ack", m.group(1))
    m = _NACK_RE.match(frame)
    if m:
        return ("nack", m.group(1), [int(x) for x in m.group(2).split(",") if x])
    return None


class Reassembler:
    """Collects parts per (sender, msgid). Returns the full text once, when
    complete; duplicate parts are ignored (mesh floods duplicate packets)."""

    def __init__(self, ttl_s: int = 3600):
        self._buf: dict[tuple[str, str], dict] = {}
        self.ttl_s = ttl_s

    def feed(self, sender: str, frame: str):
        parsed = parse_frame(frame)
        if not parsed or parsed[0] != "data":
            return None, parsed
        _, msgid, idx, total, chunk = parsed
        key = (sender, msgid)
        now = time.time()
        entry = self._buf.setdefault(
            key, {"parts": {}, "total": total, "seen": now})
        entry["seen"] = now
        if 1 <= idx <= total:
            entry["parts"][idx] = chunk
        if len(entry["parts"]) == total and all(
                i in entry["parts"] for i in range(1, total + 1)):
            text = "".join(entry["parts"][i] for i in range(1, total + 1))
            del self._buf[key]
            return text, ("complete", msgid)
        return None, ("partial", msgid)

    def missing(self, sender: str, msgid: str) -> list[int]:
        entry = self._buf.get((sender, msgid))
        if not entry:
            return []
        return [i for i in range(1, entry["total"] + 1)
                if i not in entry["parts"]]

    def expire(self):
        now = time.time()
        stale = [k for k, v in self._buf.items()
                 if now - v["seen"] > self.ttl_s]
        for k in stale:
            del self._buf[k]
        return stale
