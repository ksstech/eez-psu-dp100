#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  psu-dp100-bridge.sh  —  Manual/debug launcher for psu_dp100_bridge.py
#  For production use the systemd service:  sudo systemctl start psu-dp100-bridge
# ─────────────────────────────────────────────────────────────────────────────
DEVICE="/dev/ate-psu-dp100"      # udev symlink — see 99-ate-psu-dp100.rules
TCP_PORT="5026"
BIND_HOST="0.0.0.0"            # 127.0.0.1 = this host only

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ ! -e "$DEVICE" ]; then
    echo "NOTE: $DEVICE not present — the bridge will start and connect when it appears."
    echo "      Check: DP100 USB-A port in USBD mode, A-A cable, udev rule installed."
elif [ ! -r "$DEVICE" ] || [ ! -w "$DEVICE" ]; then
    echo "ERROR: no read/write access to $DEVICE — is $USER in group plugdev?"
    exit 1
fi

exec python3 "$SCRIPT_DIR/psu_dp100_bridge.py" --port "$DEVICE" --host "$BIND_HOST" --tcp-port "$TCP_PORT"
