# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Chunking and reassembly for the C1 mesh framing protocol.

One protocol above both meshes. Every application text message, in either
direction, is split into frames that fit the smaller budget (MeshCore).
The budget is UTF-8 bytes, not characters: an em dash or curly quote is
three bytes on the wire, and a frame is never split inside a character.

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

MAX_FRAME_BYTES = 150    # UTF-8 bytes on the wire, header included
MAX_PARTS = 999          # the header allows 3 digit part numbers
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


def _payload_budget(msgid: str) -> int:
    """Payload bytes per frame, sized for the widest possible header."""
    header = f"C1|{msgid}|{MAX_PARTS}/{MAX_PARTS}|"
    return MAX_FRAME_BYTES - len(header.encode())


def _split_utf8(text: str, budget: int) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    for ch in text:
        n = len(ch.encode())
        if cur and size + n > budget:
            parts.append("".join(cur))
            cur, size = [], 0
        cur.append(ch)
        size += n
    if cur or not parts:
        parts.append("".join(cur))
    return parts


def chunk_message(msgid: str, text: str) -> list[str]:
    parts = _split_utf8(text, _payload_budget(msgid))
    total = len(parts)
    if total > MAX_PARTS:
        raise ValueError(f"message needs {total} frames, limit is {MAX_PARTS}")
    frames = [f"C1|{msgid}|{i + 1}/{total}|{p}" for i, p in enumerate(parts)]
    assert all(len(f.encode()) <= MAX_FRAME_BYTES for f in frames), \
        "frame budget blown"
    return frames


def frame_payload_bytes() -> int:
    """Payload bytes in one frame, for a gateway (6 char) msgid."""
    return _payload_budget("000000")


def frame_count(text: str) -> int:
    return len(_split_utf8(text, _payload_budget("000000")))


def fit_frames(text: str, max_frames: int, note: str) -> str:
    """Return text unchanged if it fits in max_frames, else a prefix
    that still fits with note appended. The prefix ends at a sentence
    boundary when one falls in the last 40 percent of the budget, so a
    cut reply stops at a full sentence instead of mid thought."""
    if frame_count(text) <= max_frames:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if frame_count(text[:mid] + note) <= max_frames:
            lo = mid
        else:
            hi = mid - 1
    cut = lo
    floor = int(lo * 0.6)
    for i in range(lo - 1, floor, -1):
        if text[i] == "\n":
            cut = i
            break
        if text[i] in ".!?" and (i + 1 == len(text) or text[i + 1] in " \n"):
            cut = i + 1
            break
    return text[:cut].rstrip() + note


_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_RE = re.compile(r"^[ \t]*```.*$", re.M)
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)[^)\n]*\)")
_TABLE_RULE_RE = re.compile(r"[ \t]*\|?[ \t:|-]*-[ \t:|-]*\|?[ \t]*")
_HR_RE = re.compile(r"[ \t]*([-*_])([ \t]*\1){2,}[ \t]*")


def _plain_link(m) -> str:
    label, url = m.group(1).strip(), m.group(2)
    return url if label == url else f"{label} ({url})"


def sanitize_reply(text: str) -> str:
    """Reduce a Muse reply to plain mesh text, deterministically.

    Strips reasoning blocks and markdown formatting (fences, emphasis,
    headings, table borders, quote markers, horizontal rules), so the
    frame budget is spent on words, not formatting. What carries
    meaning stays: line breaks (one byte each; joining lines changes
    what code and commands mean), indentation, link URLs, and `|`
    outside tables, so shell pipes survive. No model is involved.
    """
    text = _THINK_RE.sub("", text)
    text = _FENCE_RE.sub("", text)            # fence lines; code is kept
    text = _AUTOLINK_RE.sub(r"\1", text)
    text = _LINK_RE.sub(_plain_link, text)
    lines = []
    for line in text.splitlines():
        if _HR_RE.fullmatch(line):
            continue
        if "|" in line and _TABLE_RULE_RE.fullmatch(line):
            continue                          # table rule row
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)    # headings
        line = re.sub(r"^\s*>\s?", "", line)             # blockquotes
        if line.lstrip().startswith("|"):     # table row: cells to spaces
            line = " ".join(c.strip() for c in line.strip().strip("|")
                            .split("|"))
        lead = line[:len(line) - len(line.lstrip())].replace("\t", "  ")
        line = lead + re.sub(r"[ \t]+", " ", line.lstrip()).rstrip()
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"\n\s*\n+", "\n", text)   # blank lines: one break
    text = text.replace("`", "")
    # Emphasis has no space just inside its markers, which is what
    # keeps arithmetic like 2 * 3 * 4 intact.
    text = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"\2", text)  # bold
    text = re.sub(r"(?<!\w)([*_])(?=\S)([^*_\n]+?)(?<=\S)\1(?!\w)",
                  r"\2", text)                                 # italic
    return text.strip()


def ack_frame(msgid: str) -> str:
    return f"A1|{msgid}"


def nack_frame(msgid: str, missing: list[int]) -> str:
    """NACK listing missing parts, truncated to fit one frame."""
    out = f"N1|{msgid}|"
    for i, idx in enumerate(missing):
        piece = f"{',' if i else ''}{idx}"
        if len((out + piece).encode()) > MAX_FRAME_BYTES:
            break
        out += piece
    return out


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

    def stalled(self, quiet_s: float):
        """Partial messages quiet for quiet_s with no NACK since their last
        frame: [(sender, msgid, missing parts)]. Each is reported once per
        quiet spell, so a NACK is not repeated until new frames arrive."""
        now = time.time()
        out = []
        for (sender, msgid), entry in self._buf.items():
            if (now - entry["seen"] >= quiet_s
                    and entry.get("nacked", 0) < entry["seen"]):
                entry["nacked"] = now
                out.append((sender, msgid, self.missing(sender, msgid)))
        return out

    def expire(self):
        now = time.time()
        stale = [k for k, v in self._buf.items()
                 if now - v["seen"] > self.ttl_s]
        for k in stale:
            del self._buf[k]
        return stale
