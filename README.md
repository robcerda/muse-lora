# LoRa to Muse gateway

A gateway that lets you talk to your own Muse agent over LoRa mesh
networks (Meshtastic and MeshCore), text only. You send a short text
message from a mesh node, a small daemon on a home gateway host passes
it to your Muse, and the reply comes back over the mesh in chunks.

Independent community project. Not affiliated with or endorsed by
Meta, the Meshtastic project, or the MeshCore project. Muse, Meshtastic
and MeshCore are names of their respective projects and owners.

The hard part of this design is not the radios. It is the LoRa to
internet to Muse hop, and that hop is what this prototype builds.

## The shape

![Architecture: handheld to Meshtastic or MeshCore mesh, to home gateway radios, to a Raspberry Pi translator, to your Muse agent over the internet, and back](docs/architecture.svg)

```
handheld —LoRa mesh→ gateway radios —USB→ gateway host —Noise session→ Muse VM
```

LoRa never touches the internet. The gateway host is a paired Muse
Gadget (Linux SDK) in its own right; the daemon here is an unprivileged
local client of that service. There is no public Muse API or webhook
for this, and Meshtastic's MQTT bridge does not help: Muse does not
consume MQTT, so the translation daemon is needed either way. USB serial
from the radios into the host is the clean path.

## What is built and verified

Pure stdlib Python, no dependencies for the core. 14 unit tests pass and
the end-to-end simulation passes (`python3 -m gateway.simulate`):

- **Framing** (`gateway/framing.py`): one protocol above both meshes.
  `C1|<msgid>|<part>/<total>|<chunk>`, 132 payload chars per frame so a
  frame fits MeshCore's smaller budget as well as Meshtastic's. ACK and
  NACK frames, out-of-order and duplicate part handling.
- **Store** (`gateway/store.py`): SQLite prompt queue, dedupe and reply
  outbox. Three acks exist in this system (LoRa delivery, Muse
  accepting the prompt, the reply reaching the handheld) and none implies
  the others; the store tracks each state separately, across restarts.
- **Muse leg** (`gateway/muse_client.py`): wraps the real CLI contract,
  verified against the SDK source on 2026-11-28:
  `musegadget send-user-msg - --session-id lora-mesh --wait 600`.
  Exit 0 = reply text. Exit 3 = sent but no answer yet, or still
  answering: the prompt WAS delivered, so the daemon never retries these.
  Exit 1 with 'May not have been delivered' = state UNKNOWN, never
  auto-retried. Other exit 1 = not delivered, safe to retry.
- **Daemon** (`gateway/daemon.py`): allowlist, rate limit, serialized
  Muse turns (the SDK allows one waiting request per chat), reply cap
  of 4 frames with a '[cut]' note, status notices back to the handheld
  ('queued', 'duplicate ignored', 'delivery uncertain'), reply resend
  until the handheld ACKs.
- **Transports** (`gateway/transports.py`): Meshtastic via the official
  Python API (send and receive wired). MeshCore via the official
  meshcore_py (send and receive wired: the radio runs on its own event
  loop thread, inbound senders are resolved from pubkey prefix to full
  public key via the contact list, and outbound sends resolve the
  allowlisted key back to the contact object, falling back to the raw
  hex key, which send_msg also accepts).

Simulation result: a 2-frame prompt survives a dropped frame and a flood
duplicate, reaches Muse exactly once, and a 255-char reply is chunked,
reassembled at the handheld and ACK-cleared from the outbox.

## Deploy on your gateway host

1. Any always-on Linux box at home (a Raspberry Pi is plenty). Install
   the Muse Gadget Linux SDK, pair it in the Muse app, confirm
   `musegadget send-user-msg - --session-id lora-mesh --wait 120` round
   trips from a shell. Install it under a low-privilege account: that
   service is what Muse can run commands through on the box.
2. Plug in a Meshtastic radio, a MeshCore radio, or both, over USB.
   Enable only the transports you configure; each is optional.
   One compact board verified to have first-party firmware for both
   roles is the Seeed XIAO ESP32-S3 & Wio-SX1262 kit (buy two, one per
   mesh): it is on Meshtastic's supported device list (web flasher
   target "Seeed Xiao ESP32-S3", and the kit ships pre-flashed), and
   MeshCore's flasher catalog lists "Seeed Studio Xiao S3 WIO" with a
   serial (USB) companion build, which is the variant this daemon
   needs. Buy the kit rather than a bare Wio-SX1262 module: the module
   version for the XIAO nRF52840 is wired differently and is not
   interchangeable.
3. Copy `gateway-config.example.json` to `gateway-config.json` and fill
   in your own node IDs in the allowlist. An empty allowlist accepts
   nobody. Run `python3 -m gateway`. To run only one mesh even when
   both are configured, pass a flag: `python3 -m gateway --meshcore`
   or `python3 -m gateway --meshtastic`. With no flags, every
   transport that has a port in the config runs. Selecting a
   transport whose port is not in the config is an error.
4. First live test needs no handheld hardware: send a prompt from the
   phone app on each mesh and watch for the chunked reply.

## Security

A mesh message that passes this gateway becomes a user message from
you in your own Muse chat. The allowlist plus application-layer framing is the
authentication, not hardening. Direct messages only, never broadcast
triggers. Neither mesh's encryption has forward secrecy; treat the mesh
as untrusted transport. Approval-gated actions still stop at the Muse
app: over LoRa the only honest answer is 'needs approval in the app'.

## Related work

Mesh to LLM bridges are an active niche, and this project is not the
first of its kind. The ones worth knowing about:

- [MESH-API](https://github.com/mr-tbot/mesh-api): an off-grid AI and
  API router for Meshtastic and MeshCore, with an MCP server and many
  API extensions (Ollama, LM Studio, AI providers, Home Assistant).
  It is a public command router: mesh nodes invoke commands and APIs.
- [meshtastic-claude-bridge](https://github.com/lizTheDeveloper/meshtastic-claude-bridge):
  Meshtastic to the Anthropic API, listening for trigger phrases in a
  channel. A stateless API chatbot, Meshtastic only.
- A long tail of channel bots and local LLM bridges (Ollama and LM
  Studio bridges, MeshCore room server bots): mostly public bots that
  answer anyone on a channel, and the local ones are offline by
  design.

How this project differs:

- The endpoint is a personal agent, not a model API. The gateway host
  is paired as a Muse Gadget, so mesh messages reach the same Muse
  agent the owner talks to in the app, with its memory, tools and
  approval flow. No API key, no bot persona, no stateless endpoint.
- Private by design: direct messages only, and a node allowlist is
  the authentication. Nothing here answers a channel or a stranger.
- One daemon and one framing protocol over both meshes, with
  delivery semantics tracked explicitly: dedupe, three separate
  acknowledgements (LoRa delivery, Muse accepting the prompt, the
  reply reaching the handheld), and no automatic retries on uncertain
  delivery.

## License

GPL-3.0-or-later. See `LICENSE`. Copyright (C) 2026 Rob Cerda.

Why GPL: the Meshtastic transport imports Meshtastic's official
Python client libraries, which are GPL-3.0, so this repo is GPL to
match. The other dependencies would have allowed a permissive
license on their own: the MeshCore transport uses the `meshcore`
Python package (MIT), and the Muse leg is arms length by design,
invoking the `musegadget` CLI as a subprocess and never linking the
Gadget SDK (Apache-2.0).

## Known gaps

- MeshCore send and receive are wired against the meshcore_py API but
  not yet exercised against real companion hardware; first live test
  may surface payload field differences in CONTACT_MSG_RECV events.
- Exit-3 replies that finish after the wait window are not recovered
  into the mesh; they land in the Muse app only. A subscribe-based
  follower (the SDK's MuseTurn machinery) is the v2 fix.
- No handheld firmware yet, by design: gateway first.
