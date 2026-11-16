#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  psu-dp100-install.sh  —  Install / update the ALIENTEK DP100 SCPI bridge
#
#  Raspberry Pi OS (bookworm) or Ubuntu.  Run as the user the service should
#  run as, from a checkout of this repo:
#      bash psu-dp100-install.sh
#  Safe to re-run: it restarts the service so updated files are loaded.
#
#  1. Python 3 present (no pip packages needed — stdlib only)
#  2. User in group plugdev (hidraw access via the udev rule)
#  3. Files to /opt/ate-psu-dp100/
#  4. udev rule: /dev/ate-psu-dp100 symlink, plugdev access, autosuspend off
#  5. systemd bridge service (enable + restart)
#  6. systemd health-check timer
#  7. Smoke test: *IDN? over TCP
# ─────────────────────────────────────────────────────────────────────────────
set -e

INSTALL_DIR="/opt/ate-psu-dp100"
SERVICE="psu-dp100-bridge"
TCP_PORT="5026"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo ""
echo "═══════════════════════════════════════════════════"
echo "  ALIENTEK DP100 SCPI bridge — installer"
echo "═══════════════════════════════════════════════════"

echo "[1/7] Python 3..."
if ! command -v python3 >/dev/null; then
    sudo apt-get update -qq && sudo apt-get install -y python3
fi
python3 --version

echo "[2/7] Group plugdev..."
if id -nG "$USER" | grep -qw plugdev; then
    echo "  $USER is in plugdev."
else
    sudo usermod -aG plugdev "$USER"
    echo "  Added $USER to plugdev (takes effect for the service at its next start)."
fi

echo "[3/7] Files -> $INSTALL_DIR..."
sudo mkdir -p "$INSTALL_DIR"
sudo cp "$SCRIPT_DIR/psu_dp100_driver.py" "$SCRIPT_DIR/psu_dp100_bridge.py" \
        "$SCRIPT_DIR/scpi_core.py" "$SCRIPT_DIR/psu-dp100-monitor.py" \
        "$SCRIPT_DIR/psu-dp100-bridge.sh" "$INSTALL_DIR/"
sudo chmod +x "$INSTALL_DIR/psu-dp100-bridge.sh"
sudo chown -R "$USER:$USER" "$INSTALL_DIR"

echo "[4/7] udev rule..."
sudo cp "$SCRIPT_DIR/99-ate-psu-dp100.rules" /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
sleep 1
if [ -e /dev/ate-psu-dp100 ]; then
    echo "  /dev/ate-psu-dp100 -> $(readlink -f /dev/ate-psu-dp100)"
else
    echo "  /dev/ate-psu-dp100 not present yet — expected if the DP100 is not connected"
    echo "  (USB-A port, USBD mode, A-A cable). It appears when plugged in."
fi

echo "[5/7] Bridge service..."
sed "s/^User=.*/User=$USER/" "$SCRIPT_DIR/ate-psu-dp100-bridge.service" \
    | sudo tee /etc/systemd/system/$SERVICE.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE" >/dev/null
# restart, not start: on a re-install the old code would otherwise keep running
sudo systemctl restart "$SERVICE"

echo "[6/7] Health-check timer..."
sed "s/^User=.*/User=$USER/" "$SCRIPT_DIR/ate-psu-dp100-monitor.service" \
    | sudo tee /etc/systemd/system/ate-psu-dp100-monitor.service >/dev/null
sudo cp "$SCRIPT_DIR/ate-psu-dp100-monitor.timer" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ate-psu-dp100-monitor.timer >/dev/null

echo "[7/7] Smoke test..."
sleep 2
IDN=$(python3 -c "
import socket
try:
    s = socket.create_connection(('127.0.0.1', $TCP_PORT), timeout=5)
    s.sendall(b'*IDN?\n'); print(s.recv(256).decode().strip())
except Exception as e:
    print('FAILED:', e)
")
echo "  *IDN? -> $IDN"

echo ""
echo "  Service : $(systemctl is-active $SERVICE)"
echo "  EEZ Studio -> Add instrument -> Ethernet  $(hostname -I | awk '{print $1}')  port $TCP_PORT"
echo "  Logs    : sudo journalctl -u $SERVICE -f"
echo "  Health  : python3 $INSTALL_DIR/psu-dp100-monitor.py"
echo ""
