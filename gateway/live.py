# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Live test: the real daemon loop and the real Muse leg, no radios.

The mesh is simulated, everything else is real: the threaded run loop,
the store, the outbox, and `musegadget send-user-msg` against your paired
Muse. Use it before the radios arrive, and after any change to the Muse
leg.

    python3 -m gateway.simulate --live <side chat UUID> [--wait 120]
    python3 -m gateway.simulate --live-mock     # same scenarios, mock Muse

Run it as the account the gateway runs as (lora-gw), so socket access is
tested too. It sends about five prompts, all starting with
"[muse-lora live test]", into the side chat you name. Use a UUID of its
own (cat /proc/sys/kernel/random/uuid) to keep them out of your mesh
chat.

Scenarios:
  turn      a two frame prompt, one frame lost then resent, one frame
            duplicated; reassembled, ACKed, answered, reply ACK clears
            the outbox. A second prompt sent while Muse is still
            thinking is ACKed at once, then answered in turn.
  cap       a long reply full of multibyte characters, length hint off:
            within the frame cap, each frame within the byte budget,
            ending in the cut note.
Replies go through the paced outbound queue (0.5 s between frames).
  restart   the daemon dies mid request; the next one marks the prompt
            unknown, tells the handheld, and never asks Muse again.
  outage    Muse unreachable: the prompt fails, backs off, the handheld
            hears about it once; after recovery it goes through.
"""
from __future__ import annotations

import os
import tempfile
import time

from . import framing, store as store_mod
from .daemon import CUT_NOTE, REPLY_MAX_FRAMES, STATUS_PREFIX, Gateway
from .muse_client import MockMuseClient, MuseResult, SubprocessMuseClient
from .store import Store
from .transports import SimulatedTransport

NODE = "!live0001"   # simulated handheld; any allowlisted ID works
TAG = "[muse-lora live test]"
MISSING_SOCKET = "/nonexistent/musegadget.sock"


class Switchable:
    """Wraps a Muse client so a scenario can take Muse down and up. For
    the real client, down means the CLI is pointed at a socket that does
    not exist, so the failure is the CLI's own."""

    def __init__(self, inner):
        self.inner = inner
        self.down = False

    def ask(self, prompt):
        if not self.down:
            return self.inner.ask(prompt)
        if isinstance(self.inner, SubprocessMuseClient):
            env = {**os.environ, "MUSEGADGET_SOCKET": MISSING_SOCKET}
            return self.inner.ask(prompt, env=env)
        return MuseResult("failed")


class LongMockMuse(MockMuseClient):
    def ask(self, prompt):
        self.prompts.append(prompt)
        if "cap test" in prompt:
            return MuseResult("ok", "Grüße aus dem Netz — „Prüfung“ läuft. " * 40)
        return MuseResult("ok", "pong")


class Handheld:
    """The far end of the simulated mesh: sends frames, reassembles what
    the gateway sends back, ACKs it like real handheld firmware would."""

    def __init__(self, sim: SimulatedTransport):
        self.sim = sim
        self.reasm = framing.Reassembler()
        self.cursor = 0
        self.counter = 0
        self.acks: set[str] = set()
        self.messages: list[tuple[str, str]] = []   # (msgid, text)
        self.frames: dict[str, list[str]] = {}      # msgid -> data frames

    def send(self, text: str, lossy: bool = False) -> str:
        self.counter += 1
        msgid = framing.new_msgid(NODE, text, self.counter)
        frames = framing.chunk_message(msgid, text)
        if lossy and len(frames) > 1:
            # Frame 1 lost, frame 2 flooded twice, then frame 1 resent.
            order = frames[1:] + frames[1:2] + frames[:1]
        else:
            order = frames
        for f in order:
            self.sim.inject(NODE, f)
        return msgid

    def read(self):
        for dest, frame in self.sim.sent[self.cursor:]:
            assert dest == NODE, f"gateway sent to {dest}"
            parsed = framing.parse_frame(frame)
            if parsed and parsed[0] == "ack":
                self.acks.add(parsed[1])
                continue
            if parsed and parsed[0] == "data":
                self.frames.setdefault(parsed[1], []).append(frame)
            text, event = self.reasm.feed("gateway", frame)
            if text is not None:
                self.messages.append((event[1], text))
                self.sim.inject(NODE, framing.ack_frame(event[1]))
        self.cursor = len(self.sim.sent)

    def replies(self):
        return [(m, t) for m, t in self.messages
                if not t.startswith(STATUS_PREFIX)]

    def statuses(self):
        return [t for _, t in self.messages if t.startswith(STATUS_PREFIX)]


class Check:
    def __init__(self, name):
        self.name = name
        self.failures: list[str] = []

    def expect(self, ok, what):
        if not ok:
            self.failures.append(what)
        return ok


def pump(gw, hand, until, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        gw.run_once()
        hand.read()
        if until():
            return True
        time.sleep(0.2)
    return False


PACING_S = 0.5      # set by run(); frames go through the paced queue


def _setup(make_muse, tmp, name, **gateway_kw):
    sim = SimulatedTransport()
    muse = Switchable(make_muse())
    path = os.path.join(tmp, f"{name}.db")
    gw = Gateway(Store(path), muse, {"sim": sim}, allowlist={NODE},
                 min_interval_s=0, reply_pacing_s=PACING_S, **gateway_kw)
    return sim, muse, gw, path, Handheld(sim)


def scenario_turn(make_muse, tmp, timeout):
    c = Check("turn")
    sim, _, gw, _, hand = _setup(make_muse, tmp, "turn")
    first = hand.send(f"{TAG} turn test, part one. Reply with just: pong. "
                      "This prompt is padded past one LoRa frame so it has "
                      "to travel as two, with one frame lost on the way.",
                      lossy=True)
    pump(gw, hand, lambda: gw._inflight is not None, 10)
    c.expect(first in hand.acks, "first prompt not ACKed")
    c.expect(gw._inflight is not None, "Muse leg did not start")
    second = hand.send(f"{TAG} turn test, part two. Reply with just: pong.")
    gw.run_once()
    hand.read()
    busy = gw._inflight is not None and gw._inflight[1] == first
    c.expect(second in hand.acks,
             "second prompt not ACKed while Muse was busy"
             if busy else "second prompt not ACKed")
    pump(gw, hand, lambda: len(hand.replies()) >= 2, timeout * 2)
    c.expect(len(hand.replies()) == 2,
             f"expected 2 replies, got {len(hand.replies())}")
    c.expect(all(t.strip() for _, t in hand.replies()), "empty reply")
    pump(gw, hand, lambda: not gw.store.pending_replies(), 5)
    c.expect(not gw.store.pending_replies(), "outbox not cleared by ACK")
    return c, hand.replies()


def scenario_cap(make_muse, tmp, timeout):
    c = Check("cap")
    # No length hint here: this checks the hard cap, so Muse must be
    # free to write long. With the hint on, Muse may well comply and
    # leave nothing to cut.
    _, _, gw, _, hand = _setup(make_muse, tmp, "cap", reply_hint="")
    hand.send(f"{TAG} cap test. Write about 900 characters of plain prose "
              "in German, with umlauts, em dashes and curly quotes. No "
              "markdown, no lists.")
    pump(gw, hand, lambda: hand.replies(), timeout)
    replies = hand.replies()
    if not c.expect(replies, "no reply"):
        return c, replies
    msgid, text = replies[0]
    frames = sorted(set(hand.frames.get(msgid, [])))
    c.expect(len(frames) <= REPLY_MAX_FRAMES,
             f"{len(frames)} frames, cap is {REPLY_MAX_FRAMES}")
    c.expect(all(len(f.encode()) <= framing.MAX_FRAME_BYTES for f in frames),
             "a frame is over the byte budget")
    c.expect(len(text.encode()) > len(text), "reply had no multibyte text")
    c.expect(text.endswith(CUT_NOTE), "long reply was not cut")
    return c, [(msgid, text)]


def scenario_restart(make_muse, tmp, timeout):
    c = Check("restart")
    sim, _, gw1, path, hand = _setup(make_muse, tmp, "restart")
    msgid = hand.send(f"{TAG} restart test. The gateway restarts while you "
                      "answer this; reply with just: pong.")
    pump(gw1, hand, lambda: gw1._inflight is not None, 10)
    # gw1 "dies" here. Its worker still finishes the one Muse request,
    # which is what a real crash after the hand-off looks like to Muse.
    asked = MockMuseClient()
    gw2 = Gateway(Store(path), Switchable(asked), {"sim": sim},
                  allowlist={NODE}, min_interval_s=0,
                  reply_pacing_s=PACING_S)
    hand.read()
    row = gw2.store.get(NODE, msgid)
    c.expect(row and row[1] == store_mod.UNKNOWN,
             f"state after restart is {row and row[1]}, want unknown")
    c.expect(any("restarted" in t for t in hand.statuses()),
             "handheld not told about the restart")
    for _ in range(5):
        gw2.run_once()
    c.expect(asked.prompts == [], "restarted gateway asked Muse again")
    gw1._results.get(timeout=timeout)    # let gw1's request finish
    return c, []


def scenario_outage(make_muse, tmp, timeout):
    c = Check("outage")
    _, muse, gw, _, hand = _setup(make_muse, tmp, "outage")
    muse.down = True
    msgid = hand.send(f"{TAG} outage test. Reply with just: pong.")
    pump(gw, hand, lambda: gw.store.get(NODE, msgid)[1] == store_mod.FAILED,
         30)
    c.expect(gw.store.get(NODE, msgid)[1] == store_mod.FAILED,
             "prompt not marked failed while Muse was down")
    gw.run_once()
    c.expect(gw.store.next_queued() is None, "no backoff after a failure")
    gw.store.db.execute("UPDATE prompts SET updated=0")   # skip the wait
    pump(gw, hand, lambda: gw.store.attempts(NODE, msgid) >= 2
         and gw._inflight is None, 30)
    notes = [t for t in hand.statuses() if "could not reach Muse" in t]
    c.expect(len(notes) == 1, f"{len(notes)} outage notices, want 1")
    muse.down = False
    gw.store.db.execute("UPDATE prompts SET updated=0")
    pump(gw, hand, lambda: hand.replies(), timeout)
    c.expect(hand.replies(), "no reply after Muse came back")
    return c, hand.replies()


SCENARIOS = [scenario_turn, scenario_cap, scenario_restart, scenario_outage]


def run(make_muse, timeout: float, out=print, pacing_s: float = 0.5) -> bool:
    global PACING_S
    PACING_S = pacing_s
    tmp = tempfile.mkdtemp(prefix="muse-lora-live-")
    ok = True
    for scenario in SCENARIOS:
        start = time.time()
        check, replies = scenario(make_muse, tmp, timeout)
        status = "PASS" if not check.failures else "FAIL"
        ok = ok and not check.failures
        out(f"{status} {check.name} ({time.time() - start:.1f}s)")
        for f in check.failures:
            out(f"     - {f}")
        for _, text in replies:
            shown = text if len(text) <= 70 else text[:67] + "..."
            out(f"     reply: {shown!r}")
    out("\nLIVE TEST OK" if ok else "\nLIVE TEST FAILED")
    return ok


def main_live(session_id: str, wait_s: int) -> int:
    client = SubprocessMuseClient(session_id, wait_s)   # validates the UUID
    return 0 if run(lambda: client, timeout=wait_s + 30) else 1


def main_mock() -> int:
    return 0 if run(LongMockMuse, timeout=10, pacing_s=0.05) else 1
