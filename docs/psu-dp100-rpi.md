# DP100 bridge on the Raspberry Pi (LAN server)

Hosts the DP100 on the RPi 5 (`vh-rp5`, 192.168.1.6) next to the EA PS2000B
bridge, so any machine on the LAN can reach it at `192.168.1.6:5026`.

```
DP100 USB-A (USBD mode) ──A-A cable──► RPi 5  /dev/ate-psu-dp100 -> /dev/hidrawN
                                         └─ ate-psu-dp100-bridge.service  (TCP 5026)
                                         └─ ate-psu-dp100-monitor.timer   (every 30 min)
EA PS2000B ────────────── USB ────────► RPi 5  /dev/ea-ps2k-port (TCP 5025, unchanged)
```

Port map on this RPi: **5025** EA PS2000B, **5026** DP100, **5027** EL15.

## 1. Connect the DP100

1. Power the DP100 from its USB-C input (PD charger or 5–32 V DC).
2. Double-click the **left** button until the status bar shows **USBD**
   (manual table 4.2.1: left button double-click = change USB-A mode).
3. Connect the DP100's **USB-A** port to an RPi USB port with the supplied
   **A-A** cable.

Check (HOST / bash):
```bash
lsusb | grep -i 2e3c
```
Expect `ID 2e3c:af01`.

## 2. Install

Copy this repo to the RPi (git clone or scp), then (HOST / bash):
```bash
bash ~/eez-psu-dp100/psu-dp100-install.sh
```
The installer:
- copies the files to `/opt/ate-psu-dp100/`;
- installs `99-ate-psu-dp100.rules` (stable `/dev/ate-psu-dp100`, group
  `plugdev`, autosuspend off);
- enables and restarts `psu-dp100-bridge` and the health-check timer;
- finishes with an `*IDN?` smoke test.

No pip packages are needed: the driver uses only the standard library.

## 3. Verify

(HOST / bash)
```bash
python3 /opt/ate-psu-dp100/psu-dp100-monitor.py
```
All stages should read PASS.

From the workstation (WORKSTATION / PowerShell):
```powershell
python -c "import socket;s=socket.create_connection(('192.168.1.6',5026),5);s.sendall(b'*IDN?\n');print(s.recv(99).decode())"
```

## Service management

(HOST / bash)
```bash
sudo systemctl status psu-dp100-bridge
sudo journalctl -u psu-dp100-bridge -f
sudo systemctl restart psu-dp100-bridge
journalctl -t ate-psu-dp100-monitor -n 20 --no-pager
```

## VirtualHere

This RPi runs VirtualHere. VirtualHere and the bridge can't both hold the
DP100. Add it to VirtualHere's ignore list; the exact syntax matters
(eez/docs/bridge-reliability-patterns.md, pattern 12). Find the config path
first (HOST / bash):
```bash
sudo journalctl -u virtualhere -n 30 --no-pager | grep "Using configuration"
```
On vh-rp5 this is `/usr/local/etc/virtualhere/config.ini`, and line 6 reads
`IgnoredDevices=232e/18` (the EA supply), checked on 2026-09-23. Change it to
`IgnoredDevices=232e/18,2e3c/af01`, then restart with
`sudo systemctl restart virtualhere`.

## Troubleshooting

| Symptom | Check |
|---|---|
| `/dev/ate-psu-dp100` missing | `lsusb` shows no `2e3c:af01`: the USB-A port is in USBH mode, or the cable/port is wrong. If `lsusb` does show it, run `sudo udevadm trigger`. |
| `Permission denied` on `/dev/hidrawN` | udev rule not installed, or the user isn't in `plugdev` (`id`). Log in again after `usermod`. |
| `MEAS?` → `9.91E+37`, `SYST:ERR?` → `-241` | Bridge running, DP100 not connected. The watchdog reconnects within about 5 s of the device appearing. |
| `OUTP ON` → `-221 … refused` | No input supply (UVP). Check `SYST:MEAS? INP`. |
| `VOLT 12` → `-221 … limited to …` | The input is too low for that output; Vout max ≈ Vin − 0.5 V. |
