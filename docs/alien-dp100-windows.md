# DP100 bridge on a Windows workstation

Runs the bridge on the PC the DP100 is plugged into, and EEZ Studio connects
to `127.0.0.1:5026`. This is the setup this repo was developed and tested on
(Windows 11, ARM64, Python 3.12).

## Prerequisites

- Python 3.10 or newer from python.org. **No pip packages**: the driver calls
  Windows' own `hid.dll` through `ctypes`. There's no hidapi to build, which
  matters on Windows-on-ARM, where hidapi has no wheel.
- No driver install: Windows binds its built-in HID driver to the DP100.
- DP100 USB-A port in **USBD** mode (double-click the left button), connected
  with the A-A cable.

Check the device is visible (WORKSTATION / PowerShell):
```powershell
Get-PnpDevice -PresentOnly | Where-Object InstanceId -match 'VID_2E3C&PID_AF01' | Select-Object FriendlyName,InstanceId
```

## Run

Double-click `alien-dp100-bridge.bat`, or (WORKSTATION / PowerShell):
```powershell
python "C:\path\to\eez-alien-dp100\alien_dp100_bridge.py" --host 127.0.0.1
```
Expected output:
```
[Bridge] ALIENTEK DP100 SCPI bridge  v1.0.0
[Bridge] Connected: ATK-DP100  HW 1.4  FW 1.5  SN 05274005  (\\?\hid#vid_2e3c&pid_af01#...)
[Bridge] Watchdog started (interval 2s)
[Bridge] Listening on 127.0.0.1:5026
```

Read-only check without the bridge (WORKSTATION / PowerShell):
```powershell
python "C:\path\to\eez-alien-dp100\alien_dp100_driver.py"
```

## EEZ Studio

1. Build or download `alien-dp100-X.Y.Z.zip`, then install it: Extensions
   Manager → ☰ → Install Extension.
2. Add instrument → **ALIENTEK DP100** → Ethernet → `127.0.0.1`, port `5026`.
3. Connect. The toolbar has **Configure**, **Live**, **Output**, **Presets**
   and **Logger**.

| Shortcut | Toolbar | What it does |
|---|---|---|
| Configure | ✓ | Output, V, I; optionally OVP/OCP (preset 1–9). The title shows Vin and max Vout. |
| Live | ✓ | V, I, P, ON/CV/CC, Vin, temperature and fault flags every 200 ms, in one SCPI message per update |
| Output | ✓ | Output on/off, showing the current state |
| Presets | ✓ | `*RCL n` (output left off) or `*SAV n`, n = 1–9 |
| Logger | ✓ | CSV logging on the bridge host (`LOG:STARt`) |
| Output On / Output Off | | |
| Settings | | OPP, OTP, backlight, beeper, reverse protection, output at power-up |
| Clear Protection | | `OUTP:PROT:CLE` |
| Log Stop | | `LOG:STOP` |
| Reset | | `*RST`, with confirmation |
| Diag | | IDN, internal voltages and temperatures, setpoints, error queue |

Each setting shortcut sends `…;:SYST:ERR:ALL?` in the same message, so a
refused setting is shown as an error toast right away. An example is `-221`
when there's no input supply.

The **Live** shortcut stops from **Scripts** in the left nav → Stop
(eez/docs/eez-live-toast-pattern.md).
