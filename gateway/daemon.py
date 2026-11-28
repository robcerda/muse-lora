# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Gateway daemon: mesh frames in, Muse prompts out, replies back.

Flow per prompt:
  frames -> Reassembler -> allowlist -> Store.accept_prompt (dedupe)
  -> immediate status reply to the handheld ('queued')
  -> serialized Muse leg (one waiting request per session)
  -> reply chunked into C1 frames on the originating transport
  -> handheld ACK (A1) marks it delivered; no ACK, it stays in the outbox
     and is resent when the node is next heard.

The daemon authenticates at the application layer: a mesh packet becomes
a user message to Muse, so only allowlisted node identities are ever
injected, direct messages only, rate limited.
"""
from __future__ import annotations

import time

from . import framing, store as store_mod
from .muse_client import MuseResult
from .transports import Transport

REPLY_CAP_CHARS = 528          # 4 frames; longer answers are cut with a note
STATUS_PREFIX = "[gw] "


class Gateway:
    def __init__(self, store, muse, transports: dict[str, Transport],
                 allowlist: set[str], min_interval_s: float = 20.0):
        self.store = store
        self.muse = muse
        self.transports = transports
        self.allowlist = allowlist
        self.min_interval_s = min_interval_s
        self.reasm = framing.Reassembler()
        self._counter = 0
        self._last_accept: dict[str, float] = {}

    # ---- outbound helpers -------------------------------------------------
    def _send_message(self, transport_name: str, dest: str, text: str) -> str:
        self._counter += 1
        msgid = framing.new_msgid("gateway", text, self._counter)
        for frame in framing.chunk_message(msgid, text):
            self.transports[transport_name].send_text(dest, frame)
        return msgid

    def _status(self, transport_name: str, dest: str, text: str):
        self._send_message(transport_name, dest, STATUS_PREFIX + text)

    # ---- inbound ----------------------------------------------------------
    def handle_frame(self, transport_name: str, sender: str, frame: str):
        # The allowlist check comes first, before reassembly and before
        # any reply. A sender who is not on the list gets nothing back:
        # no ACK, no status, no reassembly state. The gateway does not
        # confirm it exists to anyone else.
        if sender not in self.allowlist:
            return
        parsed = framing.parse_frame(frame)
        if parsed and parsed[0] == "ack":
            self.store.mark_reply(parsed[1], store_mod.DELIVERED)
            return
        text, event = self.reasm.feed(sender, frame)
        if text is None:
            return
        _, msgid = event
        t = self.transports[transport_name]
        t.send_text(sender, framing.ack_frame(msgid))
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

    def poll_transports(self):
        for name, t in self.transports.items():
            for sender, frame in t.poll():
                self.handle_frame(name, sender, frame)

    # ---- Muse leg ---------------------------------------------------------
    def process_next(self) -> bool:
        """One serialized Muse turn. Returns False when the queue is empty."""
        row = self.store.next_queued()
        if not row:
            return False
        sender, msgid, transport_name, text = row
        result: MuseResult = self.muse.ask(text)
        if result.kind == "ok":
            reply = result.text
            if len(reply) > REPLY_CAP_CHARS:
                reply = (reply[:REPLY_CAP_CHARS] +
                         " [cut: full answer is in the Muse app]")
            self.store.set_state(sender, msgid, store_mod.ANSWERED, reply)
            out_id = self._send_message(transport_name, sender, reply)
            self.store.queue_reply(out_id, sender, transport_name, reply)
            self.store.set_state(sender, msgid, store_mod.SENT)
        elif result.kind in ("no_answer", "partial"):
            self.store.set_state(sender, msgid, result.kind.upper())
            self._status(transport_name, sender,
                         "sent to Muse but no answer inside the wait "
                         "window; it may still land in the app")
        elif result.kind == "unknown":
            self.store.set_state(sender, msgid, store_mod.UNKNOWN)
            self._status(transport_name, sender,
                         "delivery to Muse is uncertain; not retrying, "
                         "check the app before resending")
        else:  # failed: not delivered, safe to retry later
            self.store.set_state(sender, msgid, store_mod.FAILED)
            self._status(transport_name, sender,
                         "could not reach Muse, will retry from the queue")
            # put it back for a later pass
            self.store.db.execute(
                "UPDATE prompts SET state=? WHERE sender=? AND msgid=?",
                (store_mod.QUEUED, sender, msgid))
            self.store.db.commit()
        return True

    def resend_pending_replies(self):
        """Replies whose handheld ACK never arrived get one resend pass
        whenever called (the run loop calls this when a node is heard)."""
        for msgid, dest, transport_name, text in self.store.pending_replies():
            for frame in framing.chunk_message(msgid, text):
                self.transports[transport_name].send_text(dest, frame)

    def run_once(self):
        self.poll_transports()
        self.process_next()
        self.reasm.expire()
