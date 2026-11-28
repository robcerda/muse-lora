# First live test

Goal: one prompt and one reply on each mesh, then prove nobody else
can get in. Run it in order. Each step has a pass condition.

## Setup

Hardware: gateway Pi, two Seeed XIAO ESP32-S3 and Wio-SX1262 kits,
antennas fitted before power, two USB data cables.

1. Pi. Run `sudo deploy/install.sh` from a terminal with your SDK
   token and phone ready; it installs the Muse Gadget SDK and pairs it
   (README, Deploy step 3). Confirm this round trips, as the gateway's
   own account:
   `echo hi | sudo -u lora-gw musegadget send-user-msg - --session-id <uuid> --wait 120`.
   Make the UUID with `cat /proc/sys/kernel/random/uuid`; it must be a
   UUID, `lora-mesh` gets HTTP 400. The first message creates the side
   chat. Keep the UUID for the config's `session_id`.
   Pass: reply text in the shell.
2. Radio A, Meshtastic. The kit ships preflashed. Set region US in the
   Meshtastic app. Write down the node ID and the node public key.
3. Radio B, MeshCore. In the MeshCore web flasher pick
   "Seeed Studio Xiao S3 WIO", serial companion build. Flash it.
   Write down its public key.
4. Plug both radios into the Pi. List `/dev/serial/by-id/` and use
   those paths in the config, not ttyUSB numbers. They survive
   replugs in the wrong order.
5. Config. Copy `gateway-config.example.json` to
   `gateway-config.json`. Fill in: both ports, your Meshtastic node ID
   and your MeshCore public key in the allowlist, your Meshtastic
   public key under `meshtastic_pubkeys`, `meshtastic_require_pki`
   left true.
6. Run `python3 -m gateway`. Pass: the startup line lists both
   transports and an allowlist count of 2.

## Positive tests

7. Meshtastic. From the phone app, DM the gateway node: `status check`.
   Pass, in order: a frame ACK, a `[gw] queued` status, then the
   reply, chunked.
8. MeshCore. DM the gateway contact the same text. Pass: same three
   steps.
9. Long prompt. Send a prompt over 132 chars. Pass: it arrives whole.
   Ask for a long answer. Pass: it stops at 4 frames and ends with the
   `[cut]` note.

## Negative tests

10. Stranger test. From any other node or identity, DM the gateway on
    each mesh. Pass: total silence. No ACK, no status, nothing in the
    queue. This is the test that matters most.
11. Channel test. Post a valid looking frame as a channel message.
    Pass: ignored on both meshes.
12. Plaintext test, Meshtastic only. Send your own node a DM with PKI
    encryption off. Pass: dropped, and the daemon log prints the PKI
    warning once.
13. Replay test. Resend the exact frames from step 7. Pass: a
    `duplicate ignored` status, and Muse gets nothing twice.

## One mesh at a time

14. Restart with `python3 -m gateway --meshcore`. Pass: a Meshtastic
    prompt gets nothing, MeshCore still works. Repeat in reverse with
    `--meshtastic`.

## Coverage, while the radios are up

15. From the Pi's location in the house, count what each mesh hears
    for an hour: Meshtastic node count in the app, MeshCore contacts
    heard. Write the two numbers down. They decide which mesh your
    handheld should treat as primary at home.

## If a step fails

- No startup line transports: config ports wrong, check step 4 paths.
- Queued but no reply: the Muse leg. Re-run the step 1 shell command.
- Reply in the app but not on the mesh: check the daemon log for the
  send path of that transport, and that the reply went out on the mesh
  the prompt came in on.
- Stranger test fails: stop. Do not use the gateway until the filter
  order is rechecked.
