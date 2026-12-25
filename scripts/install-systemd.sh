#!/usr/bin/env bash
# Install MT5 Linux Stack scripts, config template, and systemd services
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
    echo "Please run as root (sudo ./scripts/install-systemd.sh)" >&2
    exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/opt/mt5"
ENV_DIR="/etc/mt5-stack"
ENV_FILE="${ENV_DIR}/mt5.env"

mkdir -p "$INSTALL_DIR" "$ENV_DIR"

install -m 755 "${REPO_DIR}/scripts/start-stack.sh" "${INSTALL_DIR}/start-stack.sh"
install -m 755 "${REPO_DIR}/watchdog/watchdog.py" "${INSTALL_DIR}/watchdog.py"

if [ -d "${INSTALL_DIR}/prefix/drive_c" ]; then
    install -m 644 "${REPO_DIR}/bridge/mt5-bridge.py" "${INSTALL_DIR}/prefix/drive_c/mt5-bridge.py"
else
    echo "Note: ${INSTALL_DIR}/prefix/drive_c not found yet. Copy bridge/mt5-bridge.py there after initializing your Wine prefix."
fi

if [ ! -f "$ENV_FILE" ]; then
    install -m 600 "${REPO_DIR}/.env.example" "$ENV_FILE"
    echo "Created ${ENV_FILE} — edit it and set MT5_BRIDGE_TOKEN and VNC_PASSWORD before starting services."
else
    echo "Keeping existing ${ENV_FILE}"
fi

install -m 644 "${REPO_DIR}/systemd/mt5-terminal.service" /etc/systemd/system/mt5-terminal.service
install -m 644 "${REPO_DIR}/systemd/mt5-bridge.service" /etc/systemd/system/mt5-bridge.service
install -m 644 "${REPO_DIR}/systemd/mt5-watchdog.service" /etc/systemd/system/mt5-watchdog.service

systemctl daemon-reload
echo "Installed systemd units. Next steps:"
echo "  1. Edit ${ENV_FILE}"
echo "  2. systemctl enable --now mt5-terminal mt5-bridge mt5-watchdog"
