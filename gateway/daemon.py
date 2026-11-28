# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Gateway daemon: mesh frames in, Muse prompts out, replies back.

Flow per prompt:
  frames -> Reassembler -> allowlist -> Store.accept_prompt (dedupe)
  -> immediate status reply to the handheld ('queued')
  -> serialized Muse leg (one waiting request per session), on a worker
     thread so the mesh side keeps ACKing and reassembling meanwhile
  -> reply written to the outbox, then chunked into C1 frames on the
     originating transport
  -> handheld ACK (A1) marks it delivered. Without one, the reply is
     resent when the node is next heard or on a timer, up to a limit.
     A handheld NACK (N1) gets just the missing parts again.

The daemon authenticates at the application layer: a mesh packet becomes
a user message to Muse, so only allowlisted node identities are ever
injected, direct messages only, rate limited.
"""
from __future__ import annotations

import collections
import queue
import sys
import threading
import time

from . import framing, store as store_mod
from .muse_client import MuseResult
from .transports import Transport

REPLY_MAX_FRAMES = 4           # longer answers are cut with CUT_NOTE
CUT_NOTE = " [cut: full answer is in the Muse app]"
# Prepended to every mesh prompt so Muse writes short on purpose
# instead of being cut mid sentence. A soft layer only: the frame cap
# is the hard bound. {chars} is filled in from the frame cap (see
# hint_chars). Set the reply_hint config key to "" to disable, or to
# your own text, which may use {chars} too.
DEFAULT_REPLY_HINT = ("[Via LoRa mesh: reply in plain text under {chars} "
                      "characters. Longer replies are cut off.]")
HINT_HEADROOM = 0.75           # room for multibyte text: the budget is bytes
STATUS_PREFIX = "[gw] "
RESEND_AFTER_S = 300           # timer resend for an unACKed reply
RESEND_ON_HEARD_S = 60         # resend sooner once the node is heard again
MAX_REPLY_SENDS = 4            # first send plus three resends
NACK_QUIET_S = 30              # NACK a partial prompt after this much quiet


def _log(msg: str):
    print(msg, file=sys.stderr, flush=True)


def hint_chars(max_frames: int) -> int:
    """Characters the reply hint may promise for a frame cap. The cap is
    in UTF-8 bytes, so the promise keeps headroom for umlauts, dashes
    and curly quotes, and is rounded down to a multiple of 50."""
    budget = (max_frames * framing.frame_payload_bytes()
              - len(CUT_NOTE.encode()))
    return max(50, int(budget * HINT_HEADROOM) // 50 * 50)


def render_hint(hint: str | None, max_frames: int) -> str:
    template = DEFAULT_REPLY_HINT if hint is None else hint
    return template.replace("{chars}", str(hint_chars(max_frames)))


class Gateway:
    def __init__(self, store, muse, transports: dict[str, Transport],
                 allowlist: set[str], min_interval_s: float = 20.0,
                 resend_after_s: float = RESEND_AFTER_S,
                 resend_on_heard_s: float = RESEND_ON_HEARD_S,
                 max_reply_sends: int = MAX_REPLY_SENDS,
                 nack_quiet_s: float = NACK_QUIET_S,
                 reply_hint: str | None = None,
                 reply_max_frames: int = REPLY_MAX_FRAMES,
                 reply_pacing_s: float = 0.0):
        self.store = store
        self.muse = muse
        self.transports = transports
        self.allowlist = allowlist
        self.min_interval_s = min_interval_s
        self.resend_after_s = resend_after_s
        self.resend_on_heard_s = resend_on_heard_s
        self.max_reply_sends = max_reply_sends
        self.nack_quiet_s = nack_quiet_s
        self.reply_max_frames = reply_max_frames
        self.reply_hint = render_hint(reply_hint, reply_max_frames)
        self.reply_pacing_s = reply_pacing_s
        # Paced frames wait here, per transport, and flush_outbound sends
        # them as they come due. The run loop never sleeps for pacing.
        self._outq: dict[str, collections.deque] = {}
        self._next_tx: dict[str, float] = {}
        self.reasm = framing.Reassembler()
        self._counter = 0
        self._last_accept: dict[str, float] = {}
        self._sender_transport: dict[str, str] = {}
        self._inflight = None
        self._results: queue.Queue = queue.Queue()
        for sender, msgid, transport_name in store.recover_interrupted():
            _log(f"recovered {sender}/{msgid}: interrupted mid request, "
                 "marked unknown")
            if transport_name in self.transports:
                self._status(transport_name, sender,
                             "gateway restarted during a request; delivery "
                             "to Muse is uncertain, check the app before "
                             "resending")

    # ---- outbound helpers -------------------------------------------------
    def _new_msgid(self, text: str) -> str:
        self._counter += 1
        return framing.new_msgid("gateway", text, self._counter)

    def _tx(self, transport_name: str, dest: str, frames: list[str]) -> bool:
        """Send frames now, in order. A transport error is logged, never
        raised: one bad send must not take the daemon down."""
        t = self.transports[transport_name]
        for frame in frames:
            try:
                t.send_text(dest, frame)
            except Exception as exc:
                _log(f"{transport_name}: send to {dest} failed: {exc}")
                return False
        return True

    def _send_frames(self, transport_name: str, dest: str,
                     frames: list[str], urgent: bool = False) -> bool:
        """Send frames, paced by reply_pacing_s per transport. Urgent
        frames (ACK, NACK) go out at once, ahead of anything queued."""
        if urgent or self.reply_pacing_s <= 0:
            return self._tx(transport_name, dest, frames)
        q = self._outq.setdefault(transport_name, collections.deque())
        q.extend((dest, f) for f in frames)
        self.flush_outbound()
        return True

    def flush_outbound(self):
        """Send each transport's next paced frame if it is due."""
        now = time.time()
        for transport_name, q in self._outq.items():
            if q and now >= self._next_tx.get(transport_name, 0.0):
                dest, frame = q.popleft()
                self._tx(transport_name, dest, [frame])
                self._next_tx[transport_name] = now + self.reply_pacing_s

    def outbound_pending(self) -> int:
        return sum(len(q) for q in self._outq.values())

    def _queued(self, transport_name: str, msgid: str) -> bool:
        prefix = f"C1|{msgid}|"
        return any(f.startswith(prefix)
                   for _, f in self._outq.get(transport_name, ()))

    def _send_message(self, transport_name: str, dest: str, text: str) -> str:
        msgid = self._new_msgid(text)
        self._send_frames(transport_name, dest,
                          framing.chunk_message(msgid, text))
        return msgid

    def _status(self, transport_name: str, dest: str, text: str):
        self._send_message(transport_name, dest, STATUS_PREFIX + text)

    def _transmit_reply(self, msgid, dest, transport_name, text) -> bool:
        # Counted as a send even when it fails, so a broken radio cannot
        # turn the resend loop into a tight retry loop.
        ok = self._send_frames(transport_name, dest,
                               framing.chunk_message(msgid, text))
        self.store.mark_reply_sent(msgid)
        return ok

    # ---- inbound ----------------------------------------------------------
    def handle_frame(self, transport_name: str, sender: str, frame: str):
        # The allowlist check comes first, before reassembly and before
        # any reply. A sender who is not on the list gets nothing back:
        # no ACK, no status, no reassembly state. The gateway does not
        # confirm it exists to anyone else.
        if sender not in self.allowlist:
            return
        self._sender_transport[sender] = transport_name
        parsed = framing.parse_frame(frame)
        if parsed and parsed[0] == "ack":
            row = self.store.get_reply(parsed[1])
            if row and row[0] == sender:
                self.store.mark_reply(parsed[1], store_mod.DELIVERED)
            return
        if parsed and parsed[0] == "nack":
            self._resend_parts(sender, parsed[1], parsed[2])
            return
        self._handle_data(transport_name, sender, frame)
        # The node is in range right now: a good moment for a resend.
        self.resend_pending_replies(dest=sender,
                                    min_age=self.resend_on_heard_s)

    def _handle_data(self, transport_name: str, sender: str, frame: str):
        text, event = self.reasm.feed(sender, frame)
        if text is None:
            return
        _, msgid = event
        self._send_frames(transport_name, sender, [framing.ack_frame(msgid)],
                          urgent=True)
        now = time.time()
        if now - self._last_accept.get(sender, 0) < self.min_interval_s:
            self._status(transport_name, sender,
                         "rate limited, wait a moment and resend")
            return
        if not self.store.accept_prompt(sender, msgid, transport_name, text):
            self._status(transport_name, sender,
                         "duplicate ignored, original is in the queue")
            return
        self._last_accept[sender] = now
        self._status(transport_name, sender,
                     "queued, asking Muse (mesh replies are slow)")

    def _resend_parts(self, sender: str, msgid: str, parts: list[int]):
        row = self.store.get_reply(msgid)
        if not row or row[0] != sender:
            return
        dest, transport_name, text = row
        if transport_name not in self.transports:
            return
        frames = framing.chunk_message(msgid, text)
        wanted = [frames[i - 1] for i in parts if 1 <= i <= len(frames)]
        self._send_frames(transport_name, dest, wanted)

    def poll_transports(self):
        for name, t in self.transports.items():
            for sender, frame in t.poll():
                self.handle_frame(name, sender, frame)

    def nack_stalled(self):
        """Ask the handheld for the missing parts of a stalled prompt."""
        for sender, msgid, missing in self.reasm.stalled(self.nack_quiet_s):
            transport_name = self._sender_transport.get(sender)
            if transport_name and missing:
                self._send_frames(transport_name, sender,
                                  [framing.nack_frame(msgid, missing)],
                                  urgent=True)

    # ---- Muse leg ---------------------------------------------------------
    def _ask(self, text: str) -> MuseResult:
        if self.reply_hint:
            text = f"{self.reply_hint}\n\n{text}"
        try:
            return self.muse.ask(text)
        except Exception as exc:
            # Unknown, not failed: the prompt may have gone through, and
            # a retry could put it in front of Muse twice.
            _log(f"muse leg raised: {exc!r}")
            return MuseResult("unknown")

    def _finish(self, row, result: MuseResult):
        sender, msgid, transport_name, _ = row
        if result.kind == "ok":
            reply = framing.sanitize_reply(result.text)
            reply = framing.fit_frames(reply, self.reply_max_frames,
                                       CUT_NOTE)
            self.store.set_state(sender, msgid, store_mod.ANSWERED, reply)
            out_id = self._new_msgid(reply)
            # Outbox first, then the radio: if the send fails or the
            # daemon dies mid send, the resend path still has the reply.
            self.store.queue_reply(out_id, sender, transport_name, reply)
            self.store.set_state(sender, msgid, store_mod.SENT)
            self._transmit_reply(out_id, sender, transport_name, reply)
        elif result.kind in ("no_answer", "partial"):
            self.store.set_state(sender, msgid, result.kind)
            self._status(transport_name, sender,
                         "sent to Muse but no answer inside the wait "
                         "window; it may still land in the app")
        elif result.kind == "unknown":
            self.store.set_state(sender, msgid, store_mod.UNKNOWN)
            self._status(transport_name, sender,
                         "delivery to Muse is uncertain; not retrying, "
                         "check the app before resending")
        else:  # failed: not delivered, retried later with backoff
            self.store.set_state(sender, msgid, store_mod.FAILED)
            if self.store.attempts(sender, msgid) == 1:
                self._status(transport_name, sender,
                             "could not reach Muse, will keep retrying "
                             "from the queue")

    def process_next(self) -> bool:
        """One serialized Muse turn, synchronously. Returns False when
        nothing is due. The run loop uses the threaded path instead."""
        row = self.store.next_queued()
        if not row:
            return False
        self.store.mark_sending(row[0], row[1])
        self._finish(row, self._ask(row[3]))
        return True

    def _start_next(self):
        if self._inflight is not None:
            return
        row = self.store.next_queued()
        if not row:
            return
        self.store.mark_sending(row[0], row[1])
        self._inflight = row

        def work():
            self._results.put((row, self._ask(row[3])))

        threading.Thread(target=work, name="muse-leg", daemon=True).start()

    def collect_result(self, timeout: float | None = None) -> bool:
        """Apply a finished Muse turn, if any. Blocks up to timeout."""
        try:
            row, result = self._results.get(timeout=timeout) \
                if timeout else self._results.get_nowait()
        except queue.Empty:
            return False
        self._inflight = None
        self._finish(row, result)
        return True

    # ---- outbox -----------------------------------------------------------
    def resend_pending_replies(self, dest: str | None = None,
                               min_age: float | None = None):
        """Resend replies with no handheld ACK whose last send is at
        least min_age old. After max_reply_sends a reply expires."""
        min_age = self.resend_after_s if min_age is None else min_age
        now = time.time()
        for msgid, d, transport_name, text, sends, sent_at in \
                self.store.pending_replies(dest):
            if sent_at is not None and now - sent_at < min_age:
                continue
            if sends >= self.max_reply_sends:
                self.store.mark_reply(msgid, store_mod.EXPIRED)
                _log(f"reply {msgid} to {d} expired without an ACK")
                continue
            if transport_name in self.transports and \
                    not self._queued(transport_name, msgid):
                self._transmit_reply(msgid, d, transport_name, text)

    def run_once(self):
        self.flush_outbound()
        self.poll_transports()
        self.collect_result()
        self._start_next()
        self.nack_stalled()
        self.reasm.expire()
        self.resend_pending_replies()
