# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gateway import framing, store as store_mod  # noqa: E402
from gateway.daemon import Gateway  # noqa: E402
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
        self.assertEqual(self.muse.prompts, ["question?"])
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


if __name__ == "__main__":
    unittest.main()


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
