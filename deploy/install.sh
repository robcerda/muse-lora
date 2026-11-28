#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
# Install or update the gateway and the Muse Gadget Linux SDK on a Debian
# host. Idempotent. Run as root from a checkout at /opt/muse-lora:
#
#   sudo deploy/install.sh
#
# From a terminal, the SDK installer asks for your SDK token (hidden) and
# opens Bluetooth pairing for the Muse app. Without a terminal (or with
# MUSE_LORA_NO_PAIR=1) it installs the SDK unpaired; rerun from a terminal
# to add the token and pair. Does not enable muse-lora.service.
set -eu

APP=/opt/muse-lora
USER_NAME=lora-gw
CONF=/etc/muse-lora

# Muse Gadget SDK, pinned. Update both values together, after reading the
# new linux/install.sh.
SDK_COMMIT=440e06ff7122a902e552e0590cbfcf093881b34c
SDK_INSTALLER_SHA256=934057b0575b821e075b72c0b5ff80d075d8d08cabfc55c68a0982826625f6c3
SDK_REPO=https://github.com/facebookincubator/muse-gadget-sdk
# The account Muse's commands run as. Unprivileged on purpose: whatever it
# can do, your Muse can do on this host. lora-gw joins its group, which is
# what may use the SDK's local socket.
MUSE_ACCOUNT=muse

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")/.." && pwd)
[ "$here" = "$APP" ] || { echo "checkout must be at $APP, not $here" >&2; exit 1; }

# ---- accounts ----------------------------------------------------------------
if ! id "$MUSE_ACCOUNT" >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash "$MUSE_ACCOUNT"
    passwd -l "$MUSE_ACCOUNT" >/dev/null
fi
if ! id "$USER_NAME" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin "$USER_NAME"
fi
usermod -aG dialout,"$MUSE_ACCOUNT" "$USER_NAME"

# ---- Muse Gadget SDK ---------------------------------------------------------
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/sdk-install.sh" \
    "https://raw.githubusercontent.com/facebookincubator/muse-gadget-sdk/$SDK_COMMIT/linux/install.sh"
echo "$SDK_INSTALLER_SHA256  $tmp/sdk-install.sh" | sha256sum -c --quiet - ||
    { echo "SDK installer does not match its pinned checksum" >&2; exit 1; }
set -- --from "git+$SDK_REPO@$SDK_COMMIT#subdirectory=linux" --run-as "$MUSE_ACCOUNT"
if [ "${MUSE_LORA_NO_PAIR:-0}" = 1 ] || ! [ -r /dev/tty ] || ! (: </dev/tty) 2>/dev/null; then
    set -- "$@" --yes --no-pair
fi
bash "$tmp/sdk-install.sh" "$@"

# ---- gateway -----------------------------------------------------------------
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"
chown -R root:root "$APP"

install -d -m 0750 -o root -g "$USER_NAME" "$CONF"
install -m 0640 -o root -g "$USER_NAME" \
    "$APP/gateway-config.example.json" "$CONF/gateway-config.json.example"

install -m 0644 "$APP/deploy/muse-lora.service" /etc/systemd/system/muse-lora.service
systemctl daemon-reload

cd "$APP"
runuser -u "$USER_NAME" -- .venv/bin/python -m unittest discover -s tests -q
runuser -u "$USER_NAME" -- .venv/bin/python -c \
    "import meshtastic.serial_interface, meshcore"
runuser -u "$USER_NAME" -- test -r /run/musegadget/musegadget.sock -a \
    -w /run/musegadget/musegadget.sock ||
    echo "warning: $USER_NAME cannot use the musegadget socket yet" >&2
echo "installed. musegadget: $(systemctl is-active musegadget || true)," \
    "muse-lora: $(systemctl is-enabled muse-lora || true)"
