# LoRa to Muse gateway

Talk to your own Muse agent over Meshtastic and MeshCore. Text only.
You send a message from a mesh node, a daemon on a home gateway host
passes it to Muse, and the reply returns over the mesh in chunks.

Not affiliated with Meta, Meshtastic, or MeshCore.

## Shape

![Architecture diagram](docs/architecture.svg)

```
handheld -> LoRa mesh -> gateway radios -> USB -> gateway host -> Muse
```

LoRa never touches the internet. The two sides meet at the gateway
host. The host is paired as a Muse Gadget (Linux SDK); this daemon is
an unprivileged local client of that service. Muse has no public API
or webhook for this. Meshtastic MQTT bridging does not help, because
Muse does not consume MQTT.

## What is built

Pure stdlib Python for the core. 21 unit tests pass. The end to end
simulation passes: `python3 -m gateway.simulate`.

- Framing (`gateway/framing.py`). One protocol above both meshes.
  Format `C1|<msgid>|<part>/<total>|<chunk>`, 132 chars per frame, so a
  frame fits the smaller MeshCore budget. ACK and NACK frames.
  Out of order and duplicate parts handled.
- Store (`gateway/store.py`). SQLite queue for prompts and replies.
  Three acks exist in this system: LoRa delivery, Muse accepting the
  prompt, the reply reaching the handheld. None implies the others.
  Each is tracked separately, across restarts.
- Muse leg (`gateway/muse_client.py`). Wraps the Gadget CLI:
  `musegadget send-user-msg - --session-id lora-mesh --wait 600`.
  Exit 0: reply text. Exit 3: prompt delivered, no answer yet; never
  retried. Exit 1 with "May not have been delivered": delivery
  unknown; never retried. Other exit 1: not delivered; safe to retry.
  Contract verified against the SDK source on 2026-11-28.
- Daemon (`gateway/daemon.py`). Allowlist, rate limit, one Muse turn
  at a time, reply cap of 4 frames with a `[cut]` note, status notices
  to the handheld, reply resend until the handheld ACKs.
- Transports (`gateway/transports.py`). Meshtastic via the official
  Python API. MeshCore via meshcore_py. Both send and receive.

Simulation: a two frame prompt survives a dropped frame and a flood
duplicate and reaches Muse exactly once. A 255 char reply is chunked,
reassembled, and cleared on ACK.

## Deploy

1. Use an always on Linux host at home. A Raspberry Pi is enough.
   Install the Muse Gadget Linux SDK and pair it in the Muse app.
   Confirm this round trips from a shell:
   `musegadget send-user-msg - --session-id lora-mesh --wait 120`.
   Run the SDK under a low privilege account. That service is what
   Muse can run commands through on the host.
2. Plug in one radio per mesh you want, over USB. Two radios run both
   meshes at once. One radio runs one mesh.
   Radio pick, verified 2026-11-28: the Seeed XIAO ESP32-S3 and
   Wio-SX1262 kit has first party firmware for both roles. Meshtastic
   lists it as a supported device and the kit ships preflashed.
   MeshCore lists "Seeed Studio Xiao S3 WIO" in its flasher catalog
   with a serial companion build, which is the build this daemon
   needs. Buy the kit, not a bare Wio-SX1262 module. The module wired
   for the XIAO nRF52840 is not interchangeable with the ESP32-S3 one.
3. Copy `gateway-config.example.json` to `gateway-config.json` and add
   your node IDs to the allowlist. An empty allowlist accepts nobody.
   Run `python3 -m gateway`.
   Flags: `--meshcore` or `--meshtastic` runs only that transport,
   even if both are configured. No flags runs every transport that has
   a port in the config. Selecting a transport with no port in the
   config is an error.
4. First live test needs no handheld. Send a prompt from the phone app
   on each mesh and watch for the chunked reply.

## Security

A mesh message that passes this gateway becomes a user message from
you in your Muse chat. Four checks stand in front of that, in order:

1. Transport filter. Meshtastic channel traffic and packets addressed
   to other nodes are dropped in the transport. MeshCore channel
   messages are not subscribed at all. Direct messages only.
2. Meshtastic PKI. A Meshtastic DM must be PKI encrypted
   (`meshtastic_require_pki`, on by default). Only the holder of the
   sender node's private key can produce a DM the gateway node will
   decrypt, so the node ID stops being a bare claim. Setting
   `meshtastic_pubkeys` also pins each allowlisted node ID to its
   public key. MeshCore needs no equivalent switch. A MeshCore
   identity is a keypair, and the allowlist holds full public keys.
3. Allowlist. The daemon checks the sender before reassembly and
   before any reply. A sender who is not listed gets nothing back: no
   ACK, no status, no error. The gateway does not confirm it exists.
4. Dedupe and rate limit. A replayed copy of a real prompt carries the
   same message ID and is dropped as a duplicate.

Residual risks, stated plainly: anyone on the mesh can still transmit
at your gateway node, so RF jamming and airtime flooding are not
solvable at this layer. Neither mesh has forward secrecy, so treat
the mesh as untrusted transport. The gateway host sees plaintext.
Actions that need approval stop at the Muse app. Over LoRa the
answer is "needs approval in the app".

## Related work

- [MESH-API](https://github.com/mr-tbot/mesh-api). AI and API router
  for both meshes, public command model, connects nodes to Ollama, LM
  Studio, AI providers, Home Assistant.
- [meshtastic-claude-bridge](https://github.com/lizTheDeveloper/meshtastic-claude-bridge).
  Meshtastic to the Anthropic API. Channel trigger phrases. Stateless.
- Many Ollama and LM Studio bridges and channel bots. Public by
  default. The local ones are offline by design.

Differences here: the endpoint is a personal agent with memory, tools
and approvals, reached through Gadget pairing, not a model API. Access
is a private allowlist, not a channel. One daemon covers both meshes.

## License

GPL-3.0-or-later. See `LICENSE`. Copyright (C) 2026 Rob Cerda.

The Meshtastic transport imports Meshtastic's Python client, which is
GPL-3.0. This repo matches it. The MeshCore package is MIT. The Muse
leg calls the `musegadget` CLI as a subprocess and links nothing.

## Known gaps

- MeshCore paths are wired against the meshcore_py API but not yet
  run against real companion hardware.
- Replies that finish after the wait window land in the Muse app
  only. They are not recovered into the mesh. A subscribe based
  follower is the planned fix.
- No handheld firmware yet. Gateway first.
