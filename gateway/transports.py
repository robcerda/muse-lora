# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
"""Mesh transports. Both sit behind one interface so the daemon never
cares which mesh a frame arrived on.

Meshtastic: the `meshtastic` Python package, SerialInterface + pubsub
`meshtastic.receive.text`. MeshCore: the official `meshcore` Python
package (meshcore_py), serial companion, CONTACT_MSG_RECV /
CHANNEL_MSG_RECV events. Both imports are optional and lazy: the daemon
runs (and the simulator works) on a host with neither installed.
"""
from __future__ import annotations

import queue


class Transport:
    name = "base"

    def __init__(self):
        self.inbox: queue.Queue = queue.Queue()   # (sender_id, text)

    def send_text(self, dest: str, text: str):    # dest = node id / contact
        raise NotImplementedError

    def poll(self):
        """Drain inbox as a list of (sender, text)."""
        out = []
        while True:
            try:
                out.append(self.inbox.get_nowait())
            except queue.Empty:
                return out


class SimulatedTransport(Transport):
    """Loopback transport for the simulator: send_text is captured, and the
    test harness feeds inbound frames with inject()."""

    name = "sim"

    def __init__(self):
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    def send_text(self, dest, text):
        self.sent.append((dest, text))

    def inject(self, sender, text):
        self.inbox.put((sender, text))


def meshtastic_sender(packet, own_id, require_pki=True, pubkeys=None):
    """Decide whether a received Meshtastic packet may reach the daemon,
    and as whom. Returns the sender node ID, or None to drop the packet.

    Rules, in order:
    - Direct messages only. A packet addressed to the broadcast ID or
      to any other node is dropped, so channel traffic can never inject
      a prompt, even from an allowlisted node.
    - With require_pki, the packet must be a PKI encrypted DM. Only the
      holder of the sender node's private key can produce one the
      gateway node will decrypt, which is what makes the node ID more
      than a claim. Plaintext DMs are dropped.
    - If pubkeys maps node IDs to expected public keys (hex), a packet
      whose key does not match is dropped.
    """
    to_id = packet.get("toId")
    # Fail closed: until the interface reports our own node ID, nothing
    # is accepted, not even a packet that looks addressed to us.
    if not to_id or to_id == "^all" or not own_id or to_id != own_id:
        return None
    if require_pki:
        pki = packet.get("pki_encrypted", packet.get("pkiEncrypted"))
        if not pki:
            return None
        if pubkeys:
            expected = pubkeys.get(packet.get("fromId"))
            if expected:
                raw = packet.get("public_key", packet.get("publicKey", b""))
                if isinstance(raw, str):
                    import base64
                    try:
                        raw = base64.b64decode(raw)
                    except Exception:
                        return None
                if not raw or raw.hex() != expected.lower():
                    return None
    return packet.get("fromId", "?")


class MeshtasticTransport(Transport):
    name = "meshtastic"

    def __init__(self, port: str | None = None, require_pki: bool = True,
                 pubkeys: dict | None = None):
        super().__init__()
        import meshtastic.serial_interface  # noqa: F401  (optional dep)
        from pubsub import pub
        self.require_pki = require_pki
        self.pubkeys = pubkeys or {}
        self._warned_pki = False
        self._warned_own = False
        self.iface = meshtastic.serial_interface.SerialInterface(port)

        def on_receive(packet, interface=None):
            decoded = packet.get("decoded", {})
            text = decoded.get("text")
            if not text:
                return
            own = None
            iface = interface or self.iface
            try:
                own = "!%08x" % iface.myInfo.my_node_num
            except Exception:
                own = None
            if own is None and not self._warned_own:
                print("meshtastic: own node ID not known yet; dropping "
                      "every packet until the radio reports it")
                self._warned_own = True
            sender = meshtastic_sender(packet, own, self.require_pki,
                                       self.pubkeys)
            if sender is None:
                if (self.require_pki and not self._warned_pki
                        and packet.get("toId") == own):
                    print("meshtastic: dropped a DM that was not PKI "
                          "encrypted (meshtastic_require_pki is on)")
                    self._warned_pki = True
                return
            self.inbox.put((sender, text))

        pub.subscribe(on_receive, "meshtastic.receive.text")

    def send_text(self, dest, text):
        # PKI encrypted DMs when the node supports them: the reply gets
        # the same protection as the prompt.
        try:
            self.iface.sendText(text, destinationId=dest, wantAck=True)
        except TypeError:
            self.iface.sendText(text, destinationId=dest)


class MeshCoreTransport(Transport):
    """MeshCore companion radio over USB serial, via meshcore_py.

    meshcore_py is async and the daemon is not, so the radio lives on
    its own event loop in its own thread (start_sync). send_text is the
    synchronous bridge across: it schedules the send coroutine on the
    radio loop and waits for it.

    Addressing: meshcore_py's send_msg accepts a contact object, a hex
    public key string, or key bytes. The daemon's dest is the sender
    identity it recorded, which is the contact's full public key hex
    (on_msg resolves the payload's pubkey_prefix to the full key via
    the contact list, so allowlist entries and dests are full keys).
    send resolves the key back to the contact object when the radio
    knows it (a known contact carries the learned path); otherwise it
    passes the hex key through and the radio floods.
    """

    name = "meshcore"

    def __init__(self, port: str, baud: int = 115200):
        super().__init__()
        self.port, self.baud = port, baud
        self._mc = None
        self._loop = None
        self._thread = None

    async def _bootstrap(self):
        from meshcore import MeshCore, EventType
        self._mc = await MeshCore.create_serial(self.port, self.baud)

        def on_msg(event):
            payload = event.payload or {}
            sender = (payload.get("public_key")
                      or payload.get("pubkey_prefix")
                      or payload.get("sender", "?"))
            contact = self._contact_for(sender)
            if contact and contact.get("public_key"):
                sender = contact["public_key"]
            text = payload.get("text", "")
            if text:
                self.inbox.put((sender, text))

        # Direct messages only. CHANNEL_MSG_RECV is deliberately not
        # subscribed: a channel message must never reach the daemon,
        # even from an allowlisted contact.
        self._mc.subscribe(EventType.CONTACT_MSG_RECV, on_msg)
        await self._mc.start_auto_message_fetching()

    # Backwards compatible name: the bootstrap coroutine.
    start = _bootstrap

    def _contact_for(self, key_or_prefix):
        """Contact dict for a full key or a prefix, or None. The lookup
        helpers are synchronous in meshcore_py."""
        if self._mc is None or not key_or_prefix:
            return None
        get = getattr(self._mc, "get_contact_by_key_prefix", None)
        if get is None:
            return None
        try:
            return get(str(key_or_prefix)[:12])
        except Exception:
            return None

    async def _send(self, dest, text):
        target = self._contact_for(dest) or dest
        result = await self._mc.commands.send_msg(target, text)
        rtype = getattr(result, "type", None)
        if rtype is not None and "ERROR" in str(rtype):
            raise RuntimeError(
                f"meshcore send_msg failed: {getattr(result, 'payload', result)}")
        return result

    def start_sync(self, timeout: float = 30.0):
        """Run the radio loop on a daemon thread and wait until the
        companion is connected and fetching, or raise what went wrong."""
        import asyncio
        import threading

        ready = threading.Event()
        failure: list = []

        def run_loop():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            async def boot():
                try:
                    await self._bootstrap()
                except Exception as exc:  # surfaced to the caller below
                    failure.append(exc)
                finally:
                    ready.set()

            self._loop.create_task(boot())
            self._loop.run_forever()

        self._thread = threading.Thread(
            target=run_loop, name="meshcore-radio", daemon=True)
        self._thread.start()
        if not ready.wait(timeout):
            raise RuntimeError("meshcore companion did not connect in time")
        if failure:
            raise RuntimeError(f"meshcore companion failed to start: {failure[0]}")

    def send_text(self, dest, text):
        if self._mc is None or self._loop is None:
            raise RuntimeError(
                "MeshCore transport not started; call start_sync() first")
        import asyncio
        fut = asyncio.run_coroutine_threadsafe(
            self._send(dest, text), self._loop)
        try:
            # A flooded send with retries can take a while on a busy mesh.
            fut.result(timeout=90)
        except TimeoutError as exc:
            raise RuntimeError("meshcore send timed out") from exc
