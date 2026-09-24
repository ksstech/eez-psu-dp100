# eez-alien-dp100

USB-HID driver, standard-SCPI LAN bridge and EEZ Studio extension for the
**ALIENTEK DP100** (ATK-MDP100) digital power supply — 0–30 V / 0–5 A /
100 W, single output, powered from a USB-C PD/QC charger or a 5–32 V DC input.

The DP100 has no SCPI of its own: it speaks a small binary protocol over USB
HID. The bridge turns it into a network instrument that answers standard SCPI
on a raw TCP socket — the same thing a Keysight or Rigol supply does on port
5025 — so EEZ Studio, pyvisa, a test harness or `nc` can all drive it.

Architecturally this is the same three-layer design as
[eez-ea-ps2k](https://github.com/ksstech/eez-ea-ps2k), with one difference:
the command set here is real SCPI-1999, not a SCPI-like dialect
(see [Command set](#command-set)).

---

## Architecture

```
DP100  USB-A port in USBD mode  ──A-A cable──►  host (RPi or workstation)
     │   USB HID 2E3C:AF01, 64-byte reports, CRC-16/MODBUS frames
     ▼
alien_dp100_driver.py  ── AlienDp100: framing, typed accessors, presets,
     │                    system settings, CSV logging, thread-safe, reconnectable.
     │                    Standard library only (Linux hidraw / Windows hid.dll)
     ▼
alien_dp100_bridge.py  ── Dp100Bridge: SCPI command table on scpi_core.py
     │                    (parser, error queue, IEEE 488.2 status model, TCP server),
     │                    watchdog thread for reconnect + status latching
     ▼  TCP 5026, newline-terminated SCPI
     ├── EEZ Studio  ── eezstudio/: Configure, Live, Output, Presets, Logger ...
     ├── pyvisa      ── TCPIP::<host>::5026::SOCKET
     └── anything that can open a socket
```

The **USB-A** port carries the PC link, not the USB-C port. The manual,
section 4.2, says to "set the USB-A interface to slave mode (USBD)", which
you do by double-clicking the left button, "then use the A-A USB cable to
connect PC and DP100".

Like the EA bridge, each layer can be used on its own. The driver has no
networking code, and the bridge adds nothing that EEZ Studio needs specially.

## Repository structure

| Path | Purpose |
|---|---|
| `alien_dp100_driver.py` | `AlienDp100` driver. USB HID transport (Linux hidraw / Windows `hid.dll`), protocol, presets, system settings, CSV logging. Run it directly for a read-only smoke test. |
| `alien_dp100_bridge.py` | SCPI bridge: `Dp100Bridge` + `main()`. `--write-sdl` regenerates the EEZ Studio command catalogue from the live command table. |
| `scpi_core.py` | Shared SCPI-1999 parser, error queue, 488.2 status model and raw-socket server. **Identical copy** in eez-alien-el15; change one, copy to the other. |
| `alien-dp100-monitor.py` | Health check: device node → TCP → `*IDN?` → reading → error queue. Uses syslog on Linux. |
| `alien-dp100-install.sh` | One-shot RPi installer: files, udev rule, systemd service and timer, smoke test. Safe to re-run. |
| `alien-dp100-bridge.sh` / `.bat` | Manual launchers for Linux and Windows. |
| `99-alien-dp100.rules` | udev: stable `/dev/alien-dp100`, `plugdev` access, USB autosuspend off. |
| `alien-dp100-bridge.service`, `alien-dp100-monitor.{service,timer}` | systemd units. |
| `eezstudio/` | EEZ Studio extension: `package.json` (shortcuts), `.idf`, generated `.sdl`, `image.png`. |
| `build-extension-zip.py` | Builds the release zip. Verbatim copy of the family script. |
| `tests/` | `unittest` suites for the SCPI engine and the bridge (simulated DP100). Standard library only. |
| `docs/protocol.md` | The DP100 USB protocol, with per-fact sources and what was verified on hardware. |
| `docs/scpi-reference.md` | Every SCPI command, with the reasoning and sources behind the command set. |
| `docs/alien-dp100-rpi.md`, `docs/alien-dp100-windows.md` | Deployment guides. |
| `docs/DP100 Digital Power User Manual V1.2.pdf` | ALIENTEK's manual. |

Cross-instrument patterns (toast, `qts()`, bridge reliability) live in
[ksstech/eez](https://github.com/ksstech/eez); this repo does not duplicate them.

## Quick start

**Windows workstation**, with the DP100 on this PC's USB (WORKSTATION / PowerShell):
```powershell
python "C:\path\to\eez-alien-dp100\alien_dp100_bridge.py" --host 127.0.0.1
```
The DP100 is found automatically by VID:PID, so there is no COM port to set.
No `pip install` is needed either.

**Raspberry Pi** (HOST / bash, run from a checkout of this repo):
```bash
bash alien-dp100-install.sh
```

**EEZ Studio**: install `alien-dp100-X.Y.Z.zip` (see
[installing-extensions](https://github.com/ksstech/eez/blob/main/docs/installing-extensions.md)),
then *Add instrument → ALIENTEK DP100 → Ethernet → host, port 5026*.

## Command set

The model is the **Keysight E36100B**: a single-output compact bench supply
with the full SCPI-1999 tree and ten save slots, which map one-to-one onto the
DP100's ten presets. Where the E36100B has no command, the SCPI-99, R&S NGL
and EEZ BB3 forms fill the gap. Every choice and its source is in
[docs/scpi-reference.md](docs/scpi-reference.md).

```
*IDN?                       ALIENTEK,DP100,<serial>,<firmware>
APPL 12,1.5                 12 V, 1.5 A limit          APPL?  VOLT?  CURR?
OUTP ON|OFF                 OUTP?   OUTP:MODE?  -> CV|CC|OFF|NOIN
MEAS:VOLT?;CURR?;POW?       one DP100 reading, three values
SYST:MEAS? INP|VOM|USB      input voltage / max achievable Vout / 5 V rail
SYST:MEAS:TEMP? [1|2]       internal temperatures
VOLT:PROT 13  CURR:PROT 2   OVP / OCP (preset 1-9 active; see Limitations)
POW:PROT 60  SYST:TEMP:PROT 70     OPP, OTP
*SAV n / *RCL n             DP100 presets 1-9
SYST:ERR?                   -222,"Data out of range;31 not in 0..30"
STAT:QUES:COND?             bit0 OV 1 OC 3 OP 4 OT 9 UVP 10 reverse 12 not connected
LOG:STAR "/home/vh/run.csv",0.5    bridge-side CSV logging;  LOG:STOP
```

How it behaves as SCPI:
- Setting commands never reply, as on a real instrument.
- Errors go to the queue.
- Numbers come back in Keysight's NR3 form, e.g. `+1.20000000E+01`.
- A measurement that can't be taken returns `9.91E+37` (SCPI "not a number")
  and queues an error, so a polling client never stalls on a timeout.
- Several queries joined with `;` travel in one TCP round trip. `MEASure`
  queries in the same message share one device reading.

Command conventions shared with the EA bridge are the reliability
mechanisms: TCP_NODELAY, dispatch-on-timeout, watchdog reconnect and batched
reads. The command vocabulary is deliberately *not* shared. The EA bridge's
`VOLT 1,12.5` / `ERR:` dialect is custom, and this repo follows the standard
instead.

## Using it without EEZ Studio

(WORKSTATION or HOST / any shell with Python)
```python
import socket
s = socket.create_connection(("192.168.1.6", 5026), timeout=5)
f = s.makefile("rw", newline="\n")
f.write("*IDN?\n"); f.flush(); print(f.readline().strip())
f.write("APPL 5,0.5;:OUTP ON;:SYST:ERR?\n"); f.flush(); print(f.readline().strip())
f.write("MEAS:VOLT?;CURR?\n"); f.flush(); print(f.readline().strip())
```
pyvisa: `rm.open_resource("TCPIP::192.168.1.6::5026::SOCKET", read_termination="\n")`.

Direct Python, without the bridge (the driver is standard library only):
```python
from alien_dp100_driver import AlienDp100
with AlienDp100() as ps:                  # 'auto' = find by VID:PID
    ps.configure(5.0, 0.5, output_on=True)
    print(ps.get_actual())
```

## Verified on hardware

These were tested against a DP100 (HW 1.4, FW 1.5, SN 05274005) on
2026-09-23, from Windows 11 on ARM64. The unit had no input supply, so it
was in UVP state throughout:

- Device info, live readings, setpoint, all ten stored presets and the
  system block were all read. A full reading takes 11 ms (live readings
  only) or 24 ms (including output state).
- A setpoint write-and-readback, with read-merge-write for partial changes.
- The system-settings write, sent with unchanged values.
- Preset recall and save. Changing OVP/OCP through a preset, with the
  preset's stored V/I preserved. All presets were restored afterwards.
- Every EEZ shortcut, run against the live bridge through
  `eez/tools/run-shortcut.js`.
- **Firmware behaviours no source documented** (see [docs/protocol.md](docs/protocol.md)):
  - The DP100 silently caps Vset at `vo_max`, which is about Vin − 0.5 V.
  - It refuses output ON under UVP.
  - With no input it reads `vin` 0.103 V, `out_mode` 130 and `work_st` 6.

**Not yet tested:** anything with the output actually energised. That
includes the regulation readings, CC/CV reporting, the `OUTP:PROT:CLE` fault
clear, and the "re-latch" quirk takustaqu reported. It also includes the
Linux hidraw path on the RPi and USB unplug/replug recovery. The code for
each is written, and the simulated-device tests cover the bridge logic.

## Known limitations

- **OVP/OCP can only be changed through a preset.** The DP100 ignores OVP/OCP
  in its setpoint command. `VOLT:PROT`/`CURR:PROT` therefore rewrite the
  *active* preset's limits and re-select it, which turns the output off
  briefly. Preset 0 is reserved for the PC link and can't be written, so
  you need to `*RCL` a preset 1–9 first. The alternative is the front panel.
- **Vset is capped by the input.** It's a buck converter. A capped setting
  is reported as `-221 Settings conflict`, not silently accepted.
- **Front panel locks** while the PC link is open (DP100 manual §4.2).
- **One client process** can hold the USB device, so VirtualHere must
  ignore it: `IgnoredDevices=2e3c/af01`.

## Development

Run the tests (WORKSTATION / PowerShell):
```powershell
python -m unittest discover -s "C:\path\to\eez-alien-dp100\tests"
```
The bridge and the extension version independently, as in eez-ea-ps2k:
- **Bridge**: `__version__` in `alien_dp100_bridge.py`; tag `bridge-vX.Y.Z`.
- **Extension**: `version` in `eezstudio/package.json`. Before each release:
  1. Run `python alien_dp100_bridge.py --write-sdl eezstudio/alien_dp100.sdl` if commands changed.
  2. Run `node ../tools/check-shortcuts.js eezstudio/package.json`.
  3. Build with `python build-extension-zip.py`.
  4. Tag `vX.Y.Z`.

## License

MIT — see [LICENSE](LICENSE). `docs/DP100 Digital Power User Manual V1.2.pdf`
is ALIENTEK's document, included for reference.
