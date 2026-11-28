# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""The Muse leg: a paired Muse Gadget Linux SDK service on this host.

Verified against the SDK source (linux/src/musegadget/cli.py, main branch,
read 2026-11-28):

  musegadget send-user-msg - --session-id <id> --wait <SECONDS>
    message on stdin; --wait is 1..600 s; socket timeout is wait+30.
    exit 0: reply text on stdout.
    exit 3: sent, but no answer inside the window, or Muse was still
            answering ('partial'). The prompt WAS delivered; resending
            would duplicate it, so the daemon never retries these.
    exit 1: 'Not delivered' (safe to retry) or, when the service reports
            sent == 'unknown', 'May not have been delivered' on stderr
            (never auto-retry: it may have gone through).
  CLI could not start: 'failed' (nothing was sent).
  CLI hung past wait+60 s: 'unknown' (it may have been sent).

  --session-id must be a UUID. Muse answers anything else with HTTP 400
  and the CLI exits 1 'Not delivered' (seen live 2026-11-28). A UUID Muse
  has not seen yet starts a new side chat; reusing it stays in that chat.

One waiting request per chat at a time, so the daemon serializes prompts
through a single queue for its dedicated mesh session.
"""
from __future__ import annotations

import subprocess
import uuid
from dataclasses import dataclass


@dataclass
class MuseResult:
    kind: str          # ok | no_answer | partial | unknown | failed
    text: str = ""


class SubprocessMuseClient:
    def __init__(self, session_id: str, wait_s: int = 600,
                 binary: str = "musegadget"):
        try:
            uuid.UUID(session_id)
        except (ValueError, TypeError, AttributeError):
            raise ValueError(
                f"session_id must be a UUID, got {session_id!r}; make one "
                "with: cat /proc/sys/kernel/random/uuid") from None
        self.session_id = session_id
        self.wait_s = max(1, min(wait_s, 600))
        self.binary = binary

    def ask(self, prompt: str, env: dict | None = None) -> MuseResult:
        try:
            proc = subprocess.run(
                [self.binary, "send-user-msg", "-",
                 "--session-id", self.session_id,
                 "--wait", str(self.wait_s)],
                input=prompt, capture_output=True, text=True,
                timeout=self.wait_s + 60, env=env)
        except OSError:
            # The CLI never started (missing binary, bad permissions):
            # nothing reached Muse, so a retry is safe.
            return MuseResult("failed")
        except subprocess.TimeoutExpired:
            # The CLI hung past its own socket timeout. The prompt may
            # well be in Muse already: never retry.
            return MuseResult("unknown")
        if proc.returncode == 0:
            return MuseResult("ok", proc.stdout.strip())
        if proc.returncode == 3:
            if "still answering" in proc.stderr:
                return MuseResult("partial")
            return MuseResult("no_answer")
        if "May not have been delivered" in proc.stderr:
            return MuseResult("unknown")
        return MuseResult("failed")


class MockMuseClient:
    """For the simulator and tests: no pairing, no network."""

    def __init__(self, reply: str | None = None):
        self.reply = reply
        self.prompts: list[str] = []

    def ask(self, prompt: str) -> MuseResult:
        self.prompts.append(prompt)
        text = self.reply if self.reply is not None else (
            f"Echo from Muse: {prompt}")
        return MuseResult("ok", text)
