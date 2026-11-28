# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gateway import framing, store as store_mod  # noqa: E402
from gateway.daemon import REPLY_MAX_FRAMES, Gateway, render_hint  # noqa: E402

HINT = render_hint(None, REPLY_MAX_FRAMES)
from gateway.muse_client import MockMuseClient  # noqa: E402
from gateway.transports import SimulatedTransport  # noqa: E402


class FramingTests(unittest.TestCase):
    def test_roundtrip_long_text(self):
        text = "x" * 1000 + " tail"
        frames = framing.chunk_message("abc123", text)
        self.assertTrue(all(len(f) <= 160 for f in frames))
        r = framing.Reassembler()
        out = None
        for f in reversed(frames):          # out of order delivery
            out, _ = r.feed("s", f)
        self.assertEqual(out, text)

    def test_duplicate_parts_ignored(self):
        frames = framing.chunk_message("abc123", "hello world, hello mesh")
        r = framing.Reassembler()
        out = None
        for f in frames + frames:           # every frame twice
            t, _ = r.feed("s", f)
            out = out or t
        self.assertEqual(out, "hello world, hello mesh")

    def test_missing_reported(self):
        frames = framing.chunk_message("abc123", "a" * 300)
        r = framing.Reassembler()
        r.feed("s", frames[0])
        self.assertEqual(r.missing("s", "abc123"),
                         list(range(2, len(frames) + 1)))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.store = store_mod.Store(os.path.join(tmp, "t.db"))
        self.sim = SimulatedTransport()
        self.muse = MockMuseClient(reply="short answer")
        self.gw = Gateway(self.store, self.muse, {"sim": self.sim},
                          allowlist={"!ok"}, min_interval_s=0)

    def send_prompt(self, sender, text, counter=1):
        mid = framing.new_msgid(sender, text, counter)
        for f in framing.chunk_message(mid, text):
            self.sim.inject(sender, f)
        self.gw.poll_transports()
        return mid

    def test_allowlist_drops_strangers(self):
        self.send_prompt("!stranger", "inject me")
        self.gw.process_next()
        self.assertEqual(self.muse.prompts, [])

    def test_full_loop_and_state(self):
        mid = self.send_prompt("!ok", "question?")
        self.assertTrue(self.gw.process_next())
        self.assertEqual(self.muse.prompts,
                         [HINT + "\n\nquestion?"])
        row = self.store.get("!ok", mid)
        self.assertEqual(row[2], "short answer")

    def test_long_reply_capped(self):
        self.muse.reply = "y" * 5000
        self.send_prompt("!ok", "q")
        self.gw.process_next()
        texts = [f for _, f in self.sim.sent]
        joined = "".join(
            p[4] for f in texts
            if (p := framing.parse_frame(f)) and p[0] == "data")
        self.assertIn("[cut:", joined)


class _FakeCommands:
    def __init__(self):
        self.sent = []

    async def send_msg(self, target, text):
        self.sent.append((target, text))
        return None


class _FakeMeshCore:
    """Stands in for a meshcore_py client: one known contact."""

    def __init__(self):
        self.commands = _FakeCommands()
        self.contact = {"public_key": "ab" * 32, "adv_name": "Handheld"}

    def get_contact_by_key_prefix(self, prefix):
        if self.contact["public_key"].startswith(prefix):
            return self.contact
        return None


class MeshCoreTransportTests(unittest.TestCase):
    def setUp(self):
        import asyncio
        import threading
        from gateway.transports import MeshCoreTransport
        self.transport = MeshCoreTransport("/dev/null")
        self.fake = _FakeMeshCore()
        self.transport._mc = self.fake
        self.loop = asyncio.new_event_loop()
        self.transport._loop = self.loop
        self.thread = threading.Thread(
            target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)

    def test_send_resolves_contact_from_full_key(self):
        key = "ab" * 32
        self.transport.send_text(key, "hello mesh")
        self.assertEqual(self.fake.commands.sent,
                         [(self.fake.contact, "hello mesh")])

    def test_send_unknown_key_passes_hex_through(self):
        key = "cd" * 32
        self.transport.send_text(key, "flood this")
        self.assertEqual(self.fake.commands.sent, [(key, "flood this")])

    def test_send_before_start_raises(self):
        from gateway.transports import MeshCoreTransport
        fresh = MeshCoreTransport("/dev/null")
        with self.assertRaises(RuntimeError):
            fresh.send_text("ab" * 32, "too early")


class TransportSelectionTests(unittest.TestCase):
    CFG = {"meshtastic_port": "/dev/ttyUSB0", "meshcore_port": "/dev/ttyUSB1"}

    def test_no_flags_runs_all_configured(self):
        from gateway.__main__ import enabled_transports
        self.assertEqual(enabled_transports(self.CFG, None),
                         ["meshtastic", "meshcore"])

    def test_flag_selects_only_that_transport(self):
        from gateway.__main__ import enabled_transports
        self.assertEqual(enabled_transports(self.CFG, {"meshcore"}),
                         ["meshcore"])
        self.assertEqual(enabled_transports(self.CFG, {"meshtastic"}),
                         ["meshtastic"])

    def test_both_flags_run_both(self):
        from gateway.__main__ import enabled_transports
        self.assertEqual(
            enabled_transports(self.CFG, {"meshtastic", "meshcore"}),
            ["meshtastic", "meshcore"])

    def test_selected_but_unconfigured_is_an_error(self):
        from gateway.__main__ import enabled_transports
        with self.assertRaises(ValueError):
            enabled_transports({"meshtastic_port": "/dev/ttyUSB0"},
                               {"meshcore"})

    def test_parse_args(self):
        from gateway.__main__ import parse_args
        self.assertEqual(parse_args([]), ("gateway-config.json", None))
        self.assertEqual(parse_args(["cfg.json", "--meshcore"]),
                         ("cfg.json", {"meshcore"}))
        self.assertEqual(parse_args(["--meshtastic"]),
                         ("gateway-config.json", {"meshtastic"}))


class AccessControlTests(unittest.TestCase):
    def setUp(self):
        self.t = SimulatedTransport()
        self.gw = Gateway(store_mod.Store(":memory:"),
                          MockMuseClient("ok"), {"sim": self.t},
                          allowlist={"!friend"})

    def test_stranger_gets_no_ack_and_no_state(self):
        frames = framing.chunk_message("zz9999", "ignore me")
        for f in frames:
            self.gw.handle_frame("sim", "!stranger", f)
        self.assertEqual(self.t.sent, [])          # no ACK, no status
        self.assertIsNone(self.gw.store.next_queued())

    def test_stranger_ack_frame_ignored(self):
        self.gw.handle_frame("sim", "!stranger", framing.ack_frame("zz9999"))
        self.assertEqual(self.t.sent, [])


class MeshtasticSenderTests(unittest.TestCase):
    OWN = "!11111111"
    PKT = {"fromId": "!22222222", "toId": OWN, "pki_encrypted": True,
           "public_key": b"\x01" * 32}

    def test_channel_message_dropped(self):
        from gateway.transports import meshtastic_sender
        pkt = dict(self.PKT, toId="^all")
        self.assertIsNone(meshtastic_sender(pkt, self.OWN))

    def test_dm_to_someone_else_dropped(self):
        from gateway.transports import meshtastic_sender
        pkt = dict(self.PKT, toId="!33333333")
        self.assertIsNone(meshtastic_sender(pkt, self.OWN))

    def test_plaintext_dm_dropped_when_pki_required(self):
        from gateway.transports import meshtastic_sender
        pkt = dict(self.PKT, pki_encrypted=False)
        self.assertIsNone(meshtastic_sender(pkt, self.OWN))

    def test_pki_dm_accepted(self):
        from gateway.transports import meshtastic_sender
        self.assertEqual(meshtastic_sender(self.PKT, self.OWN), "!22222222")

    def test_pubkey_mismatch_dropped(self):
        from gateway.transports import meshtastic_sender
        keys = {"!22222222": "02" * 32}
        self.assertIsNone(meshtastic_sender(self.PKT, self.OWN, True, keys))
        keys = {"!22222222": "01" * 32}
        self.assertEqual(
            meshtastic_sender(self.PKT, self.OWN, True, keys), "!22222222")


# ---- review fixes: restart safety, crash safety, backoff, threading,
# ---- resend and NACK, byte budget, reply cap ----------------------------

class _FailMuse:
    def __init__(self):
        self.prompts = []

    def ask(self, prompt):
        from gateway.muse_client import MuseResult
        self.prompts.append(prompt)
        return MuseResult("failed")


class _RaisingMuse:
    def ask(self, prompt):
        raise RuntimeError("boom")


class _BlockingMuse:
    def __init__(self):
        import threading
        self.release = threading.Event()
        self.prompts = []

    def ask(self, prompt):
        from gateway.muse_client import MuseResult
        self.prompts.append(prompt)
        self.release.wait(5)
        return MuseResult("ok", "late answer")


class _FlakyTransport(SimulatedTransport):
    def __init__(self):
        super().__init__()
        self.broken = True

    def send_text(self, dest, text):
        if self.broken and text.startswith("C1|") and "[gw]" not in text:
            raise RuntimeError("radio timeout")
        super().send_text(dest, text)


def _data_texts(sent):
    """Reassemble every C1 message in a sent list: {msgid: text}."""
    r = framing.Reassembler()
    out = {}
    for _, f in sent:
        text, event = r.feed("gw", f)
        if text is not None:
            out[event[1]] = text
    return out


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.sim = SimulatedTransport()

    def gw(self, muse, transport=None, **kw):
        kw.setdefault("min_interval_s", 0)
        return Gateway(store_mod.Store(self.path), muse,
                       {"sim": transport or self.sim},
                       allowlist={"!ok"}, **kw)

    def inject(self, gw, text, sender="!ok", counter=1):
        mid = framing.new_msgid(sender, text, counter)
        for f in framing.chunk_message(mid, text):
            gw.transports["sim"].inject(sender, f)
        gw.poll_transports()
        return mid

    # 1. restart mid request never re-asks Muse
    def test_restart_mid_request_is_unknown_not_requeued(self):
        gw = self.gw(MockMuseClient("x"))
        mid = self.inject(gw, "q")
        gw.store.mark_sending("!ok", mid)          # then the process dies
        muse = MockMuseClient("x")
        gw2 = self.gw(muse)
        self.assertEqual(gw2.store.get("!ok", mid)[1], store_mod.UNKNOWN)
        self.assertFalse(gw2.process_next())
        self.assertEqual(muse.prompts, [])
        notes = _data_texts(self.sim.sent).values()
        self.assertTrue(any("restarted" in t for t in notes))

    # 2. exceptions do not kill the daemon or lose replies
    def test_muse_exception_is_unknown(self):
        gw = self.gw(_RaisingMuse())
        mid = self.inject(gw, "q")
        self.assertTrue(gw.process_next())
        self.assertEqual(gw.store.get("!ok", mid)[1], store_mod.UNKNOWN)

    def test_send_failure_keeps_reply_for_resend(self):
        flaky = _FlakyTransport()
        gw = self.gw(MockMuseClient("the answer"), flaky)
        self.inject(gw, "q")
        gw.process_next()                          # reply send raises
        pending = gw.store.pending_replies()
        self.assertEqual(len(pending), 1)
        flaky.broken = False
        gw.resend_pending_replies(min_age=0)
        self.assertIn("the answer", _data_texts(flaky.sent).values())

    def test_subprocess_errors_map_to_safe_kinds(self):
        import subprocess
        from unittest import mock
        from gateway.muse_client import SubprocessMuseClient
        sid = "00000000-0000-4000-8000-000000000000"
        c = SubprocessMuseClient(sid, binary="/nonexistent/musegadget")
        self.assertEqual(c.ask("q").kind, "failed")
        with mock.patch("subprocess.run",
                        side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertEqual(SubprocessMuseClient(sid).ask("q").kind, "unknown")

    def test_session_id_must_be_uuid(self):
        from gateway.muse_client import SubprocessMuseClient
        for bad in ("lora-mesh", "", None):
            with self.assertRaises(ValueError):
                SubprocessMuseClient(bad)

    # 3. failed prompts back off and notify once
    def test_failed_backs_off_and_notifies_once(self):
        muse = _FailMuse()
        gw = self.gw(muse)
        mid = self.inject(gw, "q")
        self.assertTrue(gw.process_next())
        self.assertFalse(gw.process_next())        # inside the backoff
        self.assertEqual(len(muse.prompts), 1)
        later = gw.store.next_queued(now=time.time() + 31)
        self.assertEqual(later[1], mid)
        gw.store.db.execute("UPDATE prompts SET updated=0")
        self.assertTrue(gw.process_next())
        notes = [t for t in _data_texts(self.sim.sent).values()
                 if "could not reach Muse" in t]
        self.assertEqual(len(notes), 1)

    def test_retry_delay_caps(self):
        self.assertEqual(store_mod.retry_delay(1), 30)
        self.assertEqual(store_mod.retry_delay(2), 60)
        self.assertEqual(store_mod.retry_delay(50), store_mod.RETRY_MAX_S)

    # 4. the mesh keeps working while Muse is thinking
    def test_mesh_acks_while_muse_blocks(self):
        muse = _BlockingMuse()
        gw = self.gw(muse)
        self.inject(gw, "first")
        gw.run_once()                              # Muse leg starts
        self.assertEqual(muse.prompts,
                         [HINT + "\n\nfirst"])
        mid2 = self.inject(gw, "second", counter=2)
        self.assertIn(framing.ack_frame(mid2), [f for _, f in self.sim.sent])
        gw.run_once()                              # still one at a time
        self.assertEqual(muse.prompts,
                         [HINT + "\n\nfirst"])
        muse.release.set()
        self.assertTrue(gw.collect_result(timeout=5))
        self.assertIn("late answer", _data_texts(self.sim.sent).values())

    # 5. resend, expiry, NACK both ways
    def test_unacked_reply_resent_then_expires(self):
        gw = self.gw(MockMuseClient("r"), max_reply_sends=3)
        self.inject(gw, "q")
        gw.process_next()
        for _ in range(5):
            gw.resend_pending_replies(min_age=0)
        replies = [f for _, f in self.sim.sent if f.endswith("|r")]
        self.assertEqual(len(replies), 3)
        self.assertEqual(gw.store.pending_replies(), [])

    def test_ack_clears_and_stops_resend(self):
        gw = self.gw(MockMuseClient("r"))
        self.inject(gw, "q")
        gw.process_next()
        out_id = gw.store.pending_replies()[0][0]
        self.sim.inject("!ok", framing.ack_frame(out_id))
        gw.poll_transports()
        self.assertEqual(gw.store.pending_replies(), [])

    def test_handheld_nack_resends_only_missing_parts(self):
        gw = self.gw(MockMuseClient("z" * 300))
        self.inject(gw, "q")
        gw.process_next()
        out_id = gw.store.pending_replies()[0][0]
        before = len(self.sim.sent)
        self.sim.inject("!ok", f"N1|{out_id}|2")
        gw.poll_transports()
        resent = [f for _, f in self.sim.sent[before:]]
        self.assertEqual(len(resent), 1)
        self.assertTrue(resent[0].startswith(f"C1|{out_id}|2/"))

    def test_gateway_nacks_stalled_prompt(self):
        gw = self.gw(MockMuseClient("r"), nack_quiet_s=0)
        frames = framing.chunk_message("abc123", "p" * 300)
        self.sim.inject("!ok", frames[0])
        gw.poll_transports()
        gw.nack_stalled()
        nacks = [f for _, f in self.sim.sent if f.startswith("N1|")]
        self.assertEqual(nacks, ["N1|abc123|2,3"])
        gw.nack_stalled()                          # not repeated
        self.assertEqual(
            len([f for _, f in self.sim.sent if f.startswith("N1|")]), 1)

    # 6. byte budget
    def test_frames_fit_utf8_budget(self):
        text = "Grüße — „Anführung“ and emoji 🚀 " * 30
        frames = framing.chunk_message("abc123", text)
        self.assertTrue(all(len(f.encode()) <= framing.MAX_FRAME_BYTES
                            for f in frames))
        r = framing.Reassembler()
        out = None
        for f in frames:
            out, _ = r.feed("s", f)
        self.assertEqual(out, text)

    # 7. the cut reply is at most 4 frames, note included
    def test_cut_reply_fits_four_frames(self):
        from gateway.daemon import CUT_NOTE, REPLY_MAX_FRAMES
        for n, body in enumerate(("y" * 5000, "— “ü” " * 500)):
            self.path = os.path.join(self.tmp, f"cut{n}.db")
            gw = self.gw(MockMuseClient(body))
            self.sim.sent.clear()
            self.inject(gw, "q", counter=len(body))
            gw.process_next()
            out_id = gw.store.pending_replies()[0][0]
            frames = [f for _, f in self.sim.sent
                      if f.startswith(f"C1|{out_id}|")]
            self.assertLessEqual(len(frames), REPLY_MAX_FRAMES)
            self.assertTrue(_data_texts(self.sim.sent)[out_id]
                            .endswith(CUT_NOTE))

    def test_short_reply_not_cut(self):
        self.assertEqual(framing.fit_frames("hi", 4, " [cut]"), "hi")


class LiveHarnessTests(unittest.TestCase):
    def test_live_scenarios_pass_against_mock(self):
        from gateway import live
        lines = []
        self.assertTrue(live.run(live.LongMockMuse, timeout=10,
                                 out=lines.append, pacing_s=0.05),
                        "\n".join(lines))

    def test_live_rejects_bad_session_id(self):
        from gateway.simulate import cli
        self.assertEqual(cli(["--live", "lora-mesh"]), 2)


class MeshtasticSenderFailClosedTests(unittest.TestCase):
    # Packet shape captured from the real meshtastic Python library:
    # camelCase fields, public key base64 encoded.
    CAPTURED = {"fromId": "!22222222", "toId": "!11111111",
                "pkiEncrypted": True,
                "publicKey": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE="}

    def test_unknown_own_id_drops_everything(self):
        from gateway.transports import meshtastic_sender
        self.assertIsNone(meshtastic_sender(self.CAPTURED, None))
        self.assertIsNone(meshtastic_sender(
            dict(self.CAPTURED, toId="^all"), None))

    def test_captured_camelcase_packet_accepted(self):
        from gateway.transports import meshtastic_sender
        self.assertEqual(
            meshtastic_sender(self.CAPTURED, "!11111111"), "!22222222")


class ReplyHintTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.store = store_mod.Store(os.path.join(tmp, "t.db"))
        self.sim = SimulatedTransport()
        self.muse = MockMuseClient(reply="short answer")

    def _run_one(self, gw, text="question?"):
        mid = framing.new_msgid("!ok", text, 1)
        for f in framing.chunk_message(mid, text):
            self.sim.inject("!ok", f)
        gw.poll_transports()
        self.assertTrue(gw.process_next())

    def test_default_hint_follows_the_frame_cap(self):
        from gateway.daemon import hint_chars
        self.assertEqual(hint_chars(4), 350)
        self.assertEqual(hint_chars(8), 750)
        gw = Gateway(self.store, self.muse, {"sim": self.sim},
                     allowlist={"!ok"}, min_interval_s=0)
        self._run_one(gw)
        hint, _, prompt = self.muse.prompts[0].partition("\n\n")
        self.assertIn("under 350 characters", hint)
        self.assertEqual(prompt, "question?")

    def test_hint_disabled_with_empty_string(self):
        gw = Gateway(self.store, self.muse, {"sim": self.sim},
                     allowlist={"!ok"}, min_interval_s=0, reply_hint="")
        self._run_one(gw)
        self.assertEqual(self.muse.prompts, ["question?"])

    def test_custom_hint_gets_chars_filled_in(self):
        gw = Gateway(self.store, self.muse, {"sim": self.sim},
                     allowlist={"!ok"}, min_interval_s=0,
                     reply_hint="max {chars}", reply_max_frames=8)
        self._run_one(gw)
        self.assertTrue(self.muse.prompts[0].startswith("max 750\n\n"))

    def test_promised_length_fits_uncut_even_multibyte(self):
        # A reply as long as the hint allows, in German with dashes and
        # curly quotes, must fit the cap without a cut.
        from gateway.daemon import CUT_NOTE, hint_chars
        for frames in (2, 4, 8, 16):
            n = hint_chars(frames)
            reply = ("Grüße aus dem Netz — „Prüfung“ läuft. " * 50)[:n]
            self.assertEqual(
                framing.fit_frames(reply, frames, CUT_NOTE), reply, frames)


class SanitizeTests(unittest.TestCase):
    def s(self, text):
        return framing.sanitize_reply(text)

    def test_strips_markdown_and_think(self):
        raw = ("<think>secret plan</think># Title\n\n"
               "**Bold** and *it* with `code`\n\n"
               "| a | b |\n|---|---|\n| 1 | 2 |\n\n> quoted\n\n---")
        self.assertEqual(self.s(raw),
                         "Title\nBold and it with code\na b\n1 2\nquoted")

    def test_keeps_line_breaks_in_code(self):
        raw = "Run:\n```sh\ncd /opt\nls -la\n```"
        self.assertEqual(self.s(raw), "Run:\ncd /opt\nls -la")

    def test_keeps_shell_pipes_and_indentation(self):
        raw = "```\nps aux | grep gw\n  indented: yes\n```"
        self.assertEqual(self.s(raw), "ps aux | grep gw\n  indented: yes")

    def test_keeps_link_urls(self):
        self.assertEqual(self.s("[the docs](https://x.example/d)"),
                         "the docs (https://x.example/d)")
        self.assertEqual(self.s("<https://x.example>"), "https://x.example")
        self.assertEqual(self.s("[https://x.example](https://x.example)"),
                         "https://x.example")

    def test_keeps_arithmetic_and_identifiers(self):
        raw = "2 * 3 * 4 and snake_case_name and a*b*c"
        self.assertEqual(self.s(raw), raw)


class ReplyShapingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.store = store_mod.Store(os.path.join(tmp, "t.db"))
        self.sim = SimulatedTransport()
        self.muse = MockMuseClient(reply="short answer")

    def _gw(self, **kw):
        return Gateway(self.store, self.muse, {"sim": self.sim},
                       allowlist={"!ok"}, min_interval_s=0,
                       reply_hint="", **kw)

    def _ask(self, gw, text="q", counter=1):
        mid = framing.new_msgid("!ok", text, counter)
        for f in framing.chunk_message(mid, text):
            self.sim.inject("!ok", f)
        gw.poll_transports()
        self.assertTrue(gw.process_next())
        return mid

    def test_fit_frames_prefers_sentence_boundary(self):
        text = "First sentence is here. " * 60
        out = framing.fit_frames(text, 4, " [cut]")
        self.assertLessEqual(framing.frame_count(out), 4)
        self.assertTrue(out.endswith("here. [cut]"), out[-30:])

    def test_fit_frames_prefers_line_end(self):
        text = "\n".join(f"line {i} with some words in it" for i in range(80))
        out = framing.fit_frames(text, 2, " [cut]")
        self.assertRegex(out, r"in it \[cut\]$")

    def test_default_cap_is_four_frames(self):
        from gateway.daemon import REPLY_MAX_FRAMES
        self.assertEqual(REPLY_MAX_FRAMES, 4)

    def test_gateway_reply_budget_configurable(self):
        gw = self._gw(reply_max_frames=2)
        self.muse.reply = "word " * 400
        self._ask(gw)
        reply_frames = [f for _, f in self.sim.sent
                        if f.startswith("C1|") and "word" in f]
        self.assertLessEqual(len(reply_frames), 2)

    def test_pacing_never_blocks_the_loop(self):
        gw = self._gw(reply_max_frames=8, reply_pacing_s=0.2)
        self.muse.reply = "x" * 900
        start = time.monotonic()
        self._ask(gw)
        self.assertLess(time.monotonic() - start, 0.15)
        self.assertGreater(gw.outbound_pending(), 0)
        # An ACK for a new prompt jumps the paced queue.
        mid2 = self._ask(gw, "second", counter=2)
        self.assertIn(framing.ack_frame(mid2), [f for _, f in self.sim.sent])

    def test_pacing_spaces_out_frames(self):
        gw = self._gw(reply_max_frames=8, reply_pacing_s=0.05)
        sent_at = []
        orig = self.sim.send_text
        self.sim.send_text = lambda d, t: (sent_at.append(time.monotonic()),
                                           orig(d, t))
        self.muse.reply = "x" * 500
        self._ask(gw)
        deadline = time.monotonic() + 5
        while gw.outbound_pending() and time.monotonic() < deadline:
            gw.flush_outbound()
            time.sleep(0.01)
        self.assertEqual(gw.outbound_pending(), 0)
        data = len([f for _, f in self.sim.sent if f.startswith("C1|")])
        self.assertGreater(data, 3)
        gaps = [b - a for a, b in zip(sent_at, sent_at[1:])]
        # Every frame after the first waited about the pacing interval.
        self.assertGreaterEqual(min(gaps[-3:]), 0.045)

    def test_no_duplicate_resend_while_still_queued(self):
        gw = self._gw(reply_max_frames=8, reply_pacing_s=10)
        self.muse.reply = "x" * 500
        self._ask(gw)
        before = gw.outbound_pending()
        gw.resend_pending_replies(min_age=0)
        self.assertEqual(gw.outbound_pending(), before)


if __name__ == "__main__":
    unittest.main()
