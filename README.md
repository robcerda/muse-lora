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

Pure stdlib Python for the core. 56 unit tests pass. The end to end
simulation passes: `python3 -m gateway.simulate`.

Live test, no radios needed: the real daemon loop and the real Muse
leg, with only the mesh simulated (`gateway/live.py`). Run it on the
gateway host, as the gateway's account, into a side chat of its own:

```
sudo -u lora-gw .venv/bin/python -m gateway.simulate \
    --live "$(cat /proc/sys/kernel/random/uuid)"
```

It sends about five prompts tagged `[muse-lora live test]` and checks
four things: a lossy two frame turn with a second prompt ACKed while
Muse is busy, the reply frame cap on a long multibyte reply, restart
recovery without a second ask, and an outage with backoff and a single
notice. `--live-mock` runs the same scenarios against a mock Muse.

- Framing (`gateway/framing.py`). One protocol above both meshes.
  Format `C1|<msgid>|<part>/<total>|<chunk>`, at most 150 UTF-8 bytes
  per frame, header included, so a frame fits the smaller MeshCore
  budget. The budget is bytes, not characters, and a frame never
  splits a character. ACK and NACK frames. Out of order and duplicate
  parts handled.
- Store (`gateway/store.py`). SQLite queue for prompts and replies.
  Three acks exist in this system: LoRa delivery, Muse accepting the
  prompt, the reply reaching the handheld. None implies the others.
  Each is tracked separately, across restarts.
- Muse leg (`gateway/muse_client.py`). Wraps the Gadget CLI:
  `musegadget send-user-msg - --session-id <uuid> --wait 600`.
  The session ID must be a UUID; Muse rejects anything else with HTTP
  400. A new UUID starts a side chat for mesh prompts. The daemon
  refuses to start without a valid one.
  Exit 0: reply text. Exit 3: prompt delivered, no answer yet; never
  retried. Exit 1 with "May not have been delivered": delivery
  unknown; never retried. Other exit 1: not delivered; safe to retry.
  CLI fails to start: not delivered. CLI hangs past its timeout:
  unknown.
  Contract verified against the SDK source on 2026-11-28.
- Daemon (`gateway/daemon.py`). Allowlist, rate limit, one Muse turn
  at a time on a worker thread, so the mesh keeps ACKing while Muse
  thinks. Status notices to the handheld.
  - Reply shaping. Every reply is reduced to plain text before
    framing: reasoning blocks, code fences, emphasis, headings, table
    borders and quote markers go. Line breaks, indentation, link URLs
    and shell pipes stay, because they carry meaning.
  - Reply cap: `reply_max_frames` frames (default 4, 1 to 16). A
    longer reply is cut with a `[cut]` note, at a sentence or line
    end when one is in the last 40 percent. Each frame costs airtime
    on every relay hop, and an unACKed reply goes out whole up to 4
    times, so raise the cap with care.
  - Pacing: `reply_pacing_s` seconds between frames on a transport
    (default 2 in the config). Frames wait in a queue that the run
    loop drains; the loop never sleeps for pacing. ACKs and NACKs skip
    the queue.
  - Length hint: every prompt starts with a line asking Muse for a
    plain reply under N characters, N worked out from the frame cap
    with headroom for multibyte text (350 at 4 frames, 750 at 8). It
    is a soft layer only; the cap is the hard bound. The hint is part
    of the message, so it shows in the Muse chat. `reply_hint` in the
    config replaces it (`{chars}` is filled in) or turns it off ("").
  - Exactly once to Muse. A prompt is marked `sending` before the
    hand-off. After a crash or restart it becomes `unknown`, the
    handheld is told, and it is never asked again.
  - Not delivered to Muse: retried with backoff from 30 s up to 30
    min. The handheld hears about it once, not on every retry.
  - Replies go to the outbox before the radio. Without a handheld
    ACK, a reply is resent after 5 min, or after 1 min once the node
    is heard again, 4 sends at most. A handheld NACK gets only the
    missing parts. A prompt stalled for 30 s with parts missing gets
    a NACK from the gateway.
  - A failed radio send or a bug in one loop pass is logged, not
    fatal.
- Transports (`gateway/transports.py`). Meshtastic via the official
  Python API. MeshCore via meshcore_py. Both send and receive.

Simulation: a two frame prompt survives a dropped frame and a flood
duplicate and reaches Muse exactly once. A 255 char reply is chunked,
reassembled, and cleared on ACK.

## Deploy

1. Use an always on Linux host at home. A Raspberry Pi is enough, with
   Bluetooth for pairing. `deploy/install.sh` (step 3) installs the
   Muse Gadget Linux SDK for you, pinned to one commit, with the SDK's
   own installer checked against a pinned SHA-256. Get an SDK token at
   gadgets.muse.ai first.
2. Plug in one radio per mesh you want, over USB. Two radios run both
   meshes at once. One radio runs one mesh.
   Radio pick, verified 2026-11-28: the Seeed XIAO ESP32-S3 and
   Wio-SX1262 kit has first party firmware for both roles. Meshtastic
   lists it as a supported device and the kit ships preflashed.
   MeshCore lists "Seeed Studio Xiao S3 WIO" in its flasher catalog
   with a serial companion build, which is the build this daemon
   needs. Buy the kit, not a bare Wio-SX1262 module. The module wired
   for the XIAO nRF52840 is not interchangeable with the ESP32-S3 one.
3. Install. Put a checkout at `/opt/muse-lora` and run
   `sudo deploy/install.sh` from a terminal (`ssh -t`), phone in hand.
   It is idempotent, so rerun it after every update. It:
   - creates `muse`, an unprivileged account with no sudo and a
     locked password. Muse's commands run as `muse`, so whatever that
     account can do, your Muse can do on this host.
   - installs the Muse Gadget SDK with `--run-as muse`. It asks for
     your SDK token (hidden) and opens Bluetooth pairing: in the Muse
     app, Settings > Devices > Developer mode, then add the device.
     Without a terminal, or with `MUSE_LORA_NO_PAIR=1`, it installs
     unpaired; rerun from a terminal to pair.
   - creates `lora-gw`, the gateway's account: no login, in `dialout`
     for the radios and in the `muse` group, which is the only group
     allowed on the SDK socket (`/run/musegadget/musegadget.sock`,
     root:muse 0660).
   - builds a venv with the pinned `requirements.txt`, writes
     `/etc/muse-lora/` with the example config, installs
     `deploy/muse-lora.service`, and runs the tests as `lora-gw`. It
     does not enable the service.

   To move the SDK pin, read the new `linux/install.sh`, then update
   `SDK_COMMIT` and `SDK_INSTALLER_SHA256` together.

   The repo is private, so the host gets it over SSH, with no GitHub
   credentials on the host:
   `git bundle create /tmp/ml.bundle main`, copy the bundle over, then
   `sudo git clone /tmp/ml.bundle /opt/muse-lora` the first time or
   `sudo git -c safe.directory=/opt/muse-lora -C /opt/muse-lora pull
   /tmp/ml.bundle main` after. The `safe.directory` flag is needed
   because the checkout is owned by root and git checks the sudo user.

   Check the Muse leg once paired, as the gateway will run it:
   `echo hi | sudo -u lora-gw musegadget send-user-msg - --session-id <uuid> --wait 120`,
   with the UUID you will put in the config as `session_id`. Make one
   with `cat /proc/sys/kernel/random/uuid`.
4. Config. Copy `/etc/muse-lora/gateway-config.json.example` to
   `/etc/muse-lora/gateway-config.json` (root:lora-gw, mode 0640). Set
   `session_id` to the UUID from step 3. Use
   `/dev/serial/by-id/` paths for the ports and add your node IDs to
   the allowlist. An empty allowlist accepts nobody. The database
   lives in `/var/lib/lora-gateway`, created by systemd.
5. Run. `sudo systemctl enable --now muse-lora`, logs with
   `journalctl -u muse-lora -f`. The unit does not start until the
   config exists. To run by hand instead:
   `python3 -m gateway <config>`.
   Flags: `--meshcore` or `--meshtastic` runs only that transport,
   even if both are configured. No flags runs every transport that has
   a port in the config. Selecting a transport with no port in the
   config is an error.
6. First live test needs no handheld. Send a prompt from the phone app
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
