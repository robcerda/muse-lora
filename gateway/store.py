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
SENDING = "sending"          # handed to Muse, outcome not yet recorded
SENT = "sent"                # reply captured and handed to the outbox
ANSWERED = "answered"        # reply captured, not yet in the outbox
NO_ANSWER = "no_answer"      # exit 3: sent, no answer inside the wait window
PARTIAL = "partial"          # exit 3: Muse was still answering at timeout
UNKNOWN = "unknown"          # delivery uncertain: never auto-retry
FAILED = "failed"            # not delivered: retried with backoff

# Reply (outbox) states
DELIVERED = "delivered"      # handheld ACKed the full reply
EXPIRED = "expired"          # sent the maximum number of times, no ACK

RETRY_BASE_S = 30
RETRY_MAX_S = 1800


def retry_delay(attempts: int) -> float:
    """Wait before retrying a FAILED prompt after `attempts` tries."""
    return min(RETRY_BASE_S * 2 ** max(attempts - 1, 0), RETRY_MAX_S)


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
            state TEXT, created REAL, sent_at REAL, sends INT DEFAULT 0)""")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(replies_out)")}
        if "sent_at" not in cols:
            self.db.execute("ALTER TABLE replies_out ADD COLUMN sent_at REAL")
        if "sends" not in cols:
            self.db.execute(
                "ALTER TABLE replies_out ADD COLUMN sends INT DEFAULT 0")
        self.db.commit()

    # ---- prompts ----------------------------------------------------------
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
            "UPDATE prompts SET state=?, reply=COALESCE(?,reply), updated=? "
            "WHERE sender=? AND msgid=?",
            (state, reply, time.time(), sender, msgid))
        self.db.commit()

    def mark_sending(self, sender, msgid):
        """Record the hand-off to Muse before it happens. A crash after
        this point leaves the row SENDING, and recover_interrupted turns
        it into UNKNOWN instead of asking Muse again."""
        self.db.execute(
            "UPDATE prompts SET state=?, attempts=attempts+1, updated=? "
            "WHERE sender=? AND msgid=?",
            (SENDING, time.time(), sender, msgid))
        self.db.commit()

    def attempts(self, sender, msgid) -> int:
        row = self.db.execute(
            "SELECT attempts FROM prompts WHERE sender=? AND msgid=?",
            (sender, msgid)).fetchone()
        return row[0] if row else 0

    def recover_interrupted(self):
        """At startup: prompts left SENDING by a crash or restart become
        UNKNOWN. Returns [(sender, msgid, transport)] so the daemon can
        tell each handheld."""
        rows = self.db.execute(
            "SELECT sender, msgid, transport FROM prompts WHERE state=?",
            (SENDING,)).fetchall()
        for sender, msgid, _ in rows:
            self.set_state(sender, msgid, UNKNOWN)
        return rows

    def get(self, sender, msgid):
        row = self.db.execute(
            "SELECT text, state, reply FROM prompts WHERE sender=? AND msgid=?",
            (sender, msgid)).fetchone()
        return row

    def next_queued(self, now: float | None = None):
        """Oldest QUEUED prompt, else the oldest FAILED prompt whose
        backoff has elapsed, else None."""
        now = time.time() if now is None else now
        row = self.db.execute(
            "SELECT sender, msgid, transport, text FROM prompts "
            "WHERE state=? ORDER BY created LIMIT 1", (QUEUED,)).fetchone()
        if row:
            return row
        for sender, msgid, transport, text, attempts, updated in self.db.execute(
                "SELECT sender, msgid, transport, text, attempts, updated "
                "FROM prompts WHERE state=? ORDER BY created", (FAILED,)):
            if now - updated >= retry_delay(attempts):
                return (sender, msgid, transport, text)
        return None

    # ---- outbox -----------------------------------------------------------
    def queue_reply(self, msgid, dest, transport, text):
        self.db.execute(
            "INSERT OR REPLACE INTO replies_out"
            "(msgid, dest, transport, text, state, created, sent_at, sends) "
            "VALUES(?,?,?,?,?,?,NULL,0)",
            (msgid, dest, transport, text, QUEUED, time.time()))
        self.db.commit()

    def get_reply(self, msgid):
        """(dest, transport, text) of a reply still awaiting its ACK."""
        return self.db.execute(
            "SELECT dest, transport, text FROM replies_out "
            "WHERE msgid=? AND state=?", (msgid, QUEUED)).fetchone()

    def pending_replies(self, dest=None):
        """Replies awaiting a handheld ACK:
        [(msgid, dest, transport, text, sends, sent_at)]."""
        sql = ("SELECT msgid, dest, transport, text, sends, sent_at "
               "FROM replies_out WHERE state=?")
        args: tuple = (QUEUED,)
        if dest is not None:
            sql += " AND dest=?"
            args += (dest,)
        return self.db.execute(sql, args).fetchall()

    def mark_reply_sent(self, msgid):
        self.db.execute(
            "UPDATE replies_out SET sends=sends+1, sent_at=? WHERE msgid=?",
            (time.time(), msgid))
        self.db.commit()

    def mark_reply(self, msgid, state):
        self.db.execute("UPDATE replies_out SET state=? WHERE msgid=?",
                        (state, msgid))
        self.db.commit()
