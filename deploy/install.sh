#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Rob Cerda
# Install or update the gateway on a Debian host. Idempotent.
# Run as root from a checkout at /opt/muse-lora:  sudo deploy/install.sh
# Does not enable the service; see the README Deploy section.
set -eu

APP=/opt/muse-lora
USER_NAME=lora-gw
CONF=/etc/muse-lora

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")/.." && pwd)
[ "$here" = "$APP" ] || { echo "checkout must be at $APP, not $here" >&2; exit 1; }

if ! id "$USER_NAME" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin --groups dialout "$USER_NAME"
fi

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
echo "installed. service: $(systemctl is-enabled muse-lora || true)"
