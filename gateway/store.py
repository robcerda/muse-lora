# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Persistent queue, dedupe and outbox for the gateway daemon (SQLite).

Three different acks exist in this system and none implies the others:
LoRa delivery, Muse accepting the prompt, and the reply reaching the
handheld. This store is what lets the daemon tell them apart and survive
restarts, internet outages and mesh outages without losing or duplicating
a prompt.
"""
from __future__ import annotations

import sqlite3
import time

# Prompt states
QUEUED = "queued"            # accepted from mesh, not yet sent to Muse
SENT = "sent"                # Muse accepted it, reply pending
ANSWERED = "answered"        # reply captured, chunking/sending to handheld
DELIVERED = "delivered"      # handheld ACKed the full reply
NO_ANSWER = "no_answer"      # exit 3: sent, no answer inside the wait window
PARTIAL = "partial"          # exit 3: Muse was still answering at timeout
UNKNOWN = "unknown"          # exit 1 'May not have been delivered': never auto-retry
FAILED = "failed"            # exit 1 not delivered: safe to retry with backoff


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS prompts(
            sender TEXT, msgid TEXT, transport TEXT, text TEXT,
            state TEXT, reply TEXT, attempts INT DEFAULT 0,
            created REAL, updated REAL,
            PRIMARY KEY(sender, msgid))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS replies_out(
            msgid TEXT PRIMARY KEY, dest TEXT, transport TEXT, text TEXT,
            state TEXT, created REAL)""")
        self.db.commit()

    def accept_prompt(self, sender, msgid, transport, text) -> bool:
        """True if new. False if this (sender, msgid) was already accepted:
        a duplicate prompt must never reach Muse twice."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO prompts VALUES(?,?,?,?,?,?,0,?,?)",
            (sender, msgid, transport, text, QUEUED, None,
             time.time(), time.time()))
        self.db.commit()
        return cur.rowcount == 1

    def set_state(self, sender, msgid, state, reply=None):
        self.db.execute(
            "UPDATE prompts SET state=?, reply=COALESCE(?,reply), "
            "attempts=attempts+1, updated=? WHERE sender=? AND msgid=?",
            (state, reply, time.time(), sender, msgid))
        self.db.commit()

    def get(self, sender, msgid):
        row = self.db.execute(
            "SELECT text, state, reply FROM prompts WHERE sender=? AND msgid=?",
            (sender, msgid)).fetchone()
        return row

    def next_queued(self):
        return self.db.execute(
            "SELECT sender, msgid, transport, text FROM prompts "
            "WHERE state=? ORDER BY created LIMIT 1", (QUEUED,)).fetchone()

    def queue_reply(self, msgid, dest, transport, text):
        self.db.execute(
            "INSERT OR REPLACE INTO replies_out VALUES(?,?,?,?,?,?)",
            (msgid, dest, transport, text, QUEUED, time.time()))
        self.db.commit()

    def pending_replies(self):
        return self.db.execute(
            "SELECT msgid, dest, transport, text FROM replies_out "
            "WHERE state=?", (QUEUED,)).fetchall()

    def mark_reply(self, msgid, state):
        self.db.execute("UPDATE replies_out SET state=? WHERE msgid=?",
                        (state, msgid))
        self.db.commit()
