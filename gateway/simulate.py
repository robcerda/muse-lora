# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""End-to-end simulation with no radios and no Muse pairing.

A handheld sends a multi-frame prompt over a lossy simulated mesh
(one frame dropped then NACK-resent, one frame duplicated by flooding),
the gateway dedupes, asks the mock Muse, and chunks a long reply back.
The handheld reassembles it and ACKs.

Run from the project root:  python3 -m gateway.simulate

With --live <side chat UUID>, runs gateway/live.py instead: the real
daemon loop against your paired Muse, mesh still simulated. --live-mock
runs the same scenarios against a mock Muse.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile

from . import framing
from .daemon import Gateway
from .muse_client import MockMuseClient
from .store import Store
from .transports import SimulatedTransport

HANDHELD = "!user01"  # example node ID, yours will differ


def main():
    tmp = tempfile.mkdtemp()
    store = Store(os.path.join(tmp, "gw.db"))
    sim = SimulatedTransport()
    muse = MockMuseClient(reply=(
        "Gateway loop works. This reply is deliberately long so it has to "
        "be split across several LoRa frames, reassembled at the handheld, "
        "and acknowledged before the gateway clears it from the outbox. "
        "Nothing here used a radio, a network, or a real Muse session."))
    # No length hint: this checks that the prompt arrives byte for byte.
    gw = Gateway(store, muse, {"sim": sim}, allowlist={HANDHELD},
                 min_interval_s=0, reply_hint="")

    prompt = ("What is the capital of France, and name one museum there? "
              "This prompt is deliberately padded out with extra words so "
              "that it runs past a single frame and has to travel as two.")
    msgid = framing.new_msgid(HANDHELD, prompt, 1)
    frames = framing.chunk_message(msgid, prompt)
    print(f"handheld -> mesh: {len(frames)} frames for msgid {msgid}")

    # Lossy mesh: deliver frame 2 twice (flood duplicate), drop frame 1,
    # then the handheld resends frame 1 after a NACK timeout.
    order = frames[1:] + frames[1:2] + frames[:1]
    for f in order:
        sim.inject(HANDHELD, f)
    gw.poll_transports()
    assert muse.prompts == [], "Muse must not be asked before reassembly"
    gw.process_next()
    assert muse.prompts == [prompt], f"prompt mangled: {muse.prompts}"

    # Duplicate of the whole prompt arrives late (mesh retry): deduped.
    for f in frames:
        sim.inject(HANDHELD, f)
    gw.poll_transports()
    gw.process_next()
    assert muse.prompts == [prompt], "duplicate prompt reached Muse"

    # Handheld side: collect everything the gateway sent back (status
    # notices plus the reply itself, each a separate C1 message).
    hand = framing.Reassembler()
    received = []
    acked = []
    for dest, frame in sim.sent:
        assert dest == HANDHELD
        text, event = hand.feed("gateway", frame)
        if text is not None:
            received.append(text)
            acked.append(event[1])
    replies = [t for t in received if t.startswith("Gateway loop works")]
    assert replies, f"no reply among: {received}"
    reply_text = replies[0]
    print(f"mesh -> handheld: reply reassembled ({len(reply_text)} chars), "
          f"plus {len(received) - 1} gateway status notices")

    # Handheld ACKs the reply; gateway clears the outbox entry.
    for mid in acked:
        sim.inject(HANDHELD, framing.ack_frame(mid))
    gw.poll_transports()
    assert store.pending_replies() == [], "outbox not cleared after ACK"
    print("handheld ACK cleared the gateway outbox")
    print("\nSIMULATION OK: prompt deduped, reply chunked, ACK tracked.")


def cli(argv=None) -> int:
    p = argparse.ArgumentParser(prog="gateway.simulate")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--live", metavar="UUID",
                   help="run the live test against your paired Muse, "
                        "posting into this side chat")
    g.add_argument("--live-mock", action="store_true",
                   help="run the live test scenarios against a mock Muse")
    p.add_argument("--wait", type=int, default=120,
                   help="seconds to wait for each Muse answer (default 120)")
    args = p.parse_args(argv)
    if args.live or args.live_mock:
        from . import live
        if args.live_mock:
            return live.main_mock()
        try:
            return live.main_live(args.live, args.wait)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    main()
    return 0


if __name__ == "__main__":
    sys.exit(cli())
