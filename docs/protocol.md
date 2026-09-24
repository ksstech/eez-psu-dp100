# ALIENTEK DP100 USB protocol

The DP100's host protocol, as implemented by `alien_dp100_driver.py`. ALIENTEK
publishes no protocol document, so everything here comes from the sources
below. Each fact names its source.

**Labels**
- **[HW]** — verified on this project's unit (HW 1.4 / FW 1.5, SN 05274005)
  on 2026-09-23.
- **[INFERENCE]** — reasoning, not observation.

## Sources

| Source | What it is | Weight |
|---|---|---|
| `ATK-DP100DLL(x64)_2.0.dll` | ALIENTEK's own .NET library. It isn't obfuscated, so its structs and method IL were disassembled directly. It's redistributed in [ElluIFX/DP100-PyQt5-GUI](https://github.com/ElluIFX/DP100-PyQt5-GUI/tree/DP100/dp100) (sha256 `8ca927d3…c99a`). | Primary: shows what the vendor software actually sends |
| [jjcarrier/vicon](https://github.com/jjcarrier/vicon) `libdp100` (MIT) | C# library derived from the same DLL, used on real units, with a Wireshark dissector | Best open-source implementation; agrees with the DLL throughout |
| [AndySze/dp100-cli](https://github.com/AndySze/dp100-cli) (MIT) `docs/PROTOCOL.md` | Python CLI, verified on macOS | Captured examples |
| [weigu1/dp100_manipulator](https://github.com/weigu1/dp100_manipulator) issue #1; weigu.lu USB sniff | The vendor DLL's own frame log (FW 1.5); USB descriptor capture | Real wire captures |
| [kapouchima/dp100_skill](https://github.com/kapouchima/dp100_skill) (MIT) | Consolidated notes with hardware tests | Quirks |
| [takustaqu/dp100webdash](https://github.com/takustaqu/dp100webdash) (MIT) | WebHID implementation | "Re-latch" quirk |
| DP100 User Manual V1.2 (`docs/`) | ALIENTEK | Specs, ranges, USB-A modes, panel lock |

**Known-wrong source.** lessu/open_dp100 `DP100_Protocol.md`, the most-copied
write-up, says of itself that it was "dumped from the DLL, NOT tested". Its
SYSTEM_INFO, SCAN_OUT and SERIAL_OUT layouts disagree with the DLL. Several
Python projects inherited those errors.

## Transport

| Item | Value |
|---|---|
| USB ID | VID `2E3C`, PID `AF01`. Strings `ALIENTEK` / `ATK-MDP100`, bcdDevice `0200` **[HW]** |
| Class | HID, vendor usage page `0xFF00`, usage 1. The Windows HidP caps show a 65-byte input, 65-byte output and 2-byte feature report (report ID byte + 64) **[HW]** |
| Port | The **USB-A** port in **USBD** mode, over an A-A cable (manual §4.2). The USB-C port is power input only. |
| Report ID | None. Windows needs a leading `0x00` (65-byte write) **[HW]**. On Linux, hidraw takes `0x00` + 64 and usbhid strips the zero (kernel `usbhid_output_report`) **[INFERENCE: read from kernel behaviour descriptions; not yet run on the RPi]**. |
| Stale bytes | Replies can carry leftover bytes after the CRC (weigu capture). Always parse by the length byte. |

## Frame

```
offset 0      1      2      3      4 .. 3+N   4+N .. 5+N
       FB|FA  func   seq    N      data       CRC-16/MODBUS, little-endian
```
- `FB` goes host → device and `FA` goes device → host.
- The CRC uses init `0xFFFF` and reflected poly `0xA001`, with no final XOR,
  computed over bytes 0 .. 3+N. The check value for `"123456789"` is
  `0x4B37`.
- All multi-byte fields are little-endian.
- The vendor DLL always sends `seq` = 0 except during firmware transfer.

## Function codes

| Code | Name (DLL enum) | Driver use |
|---|---|---|
| `0x10` | DEVICE_INFO | read identity |
| `0x30` | BASIC_INFO | live readings |
| `0x35` | BASIC_SET | setpoint, output, presets (sub-op in byte 0) |
| `0x40` | SYSTEM_INFO | system settings, **read and write** (the DLL sends `0x40` for writes; `0x45` doesn't work — vicon, takustaqu) |
| `0x11`–`0x15` | firmware update | **never sent**: `build_frame()` refuses them |
| `0x50`, `0x55`, `0x80` | scan out, serial out, disconnect | not used |

### 0x10 DEVICE_INFO → 40 bytes

| Off | Type | Field |
|---|---|---|
| 0 | char[16] | model, NUL-terminated (`ATK-DP100`) |
| 16, 18, 20 | u16 | hardware / app / boot version × 10 |
| 22 | u16 | `0x00AA` = running the application, otherwise the bootloader |
| 24 | u8[12] | serial. The DLL shows the last 4 bytes as 8 hex digits, and the bridge uses the same for `*IDN?` |
| 36, 38, 39 | u16, u8, u8 | year, month, day. Whether this is a build date or a manufacturing date is unverified. |

**[HW]** `ATK-DP100`, HW 1.4, FW 1.5, boot 1.1, APP area, serial
`…05274005`, date 2025-08-12.

### 0x30 BASIC_INFO → 16 bytes

| Off | Type | Field | Unit |
|---|---|---|---|
| 0 | u16 | vin | mV |
| 2 | u16 | vout | mV |
| 4 | u16 | iout | mA |
| 6 | u16 | vo_max (the maximum achievable Vout for the present input) | mV |
| 8, 10 | u16 | temp1, temp2 | 0.1 °C |
| 12 | u16 | dc5v | mV |
| 14 | u8 | out_mode: 0 CC, 1 CV, 2 OFF, 130 no input | |
| 15 | u8 | work_st: 0 OK, 1 OVP, 2 OCP, 3 OPP, 4 OTP, 5 REP, 6 UVP (vicon enum) | |

`out_mode` reads 2 whenever the output is off, so it doesn't tell you whether
the output is enabled. Use BASIC_SET `state` for that.

**[HW] With no input supply**, all of the following were read:
`vin` = 0.103 V, `vo_max` = 0.060 V, `dc5v` = 0.137 V, `out_mode` = 130,
`work_st` = 6 (UVP). The unit answers every command in this state. That
it's running from USB-A VBUS is **[INFERENCE]**, since the USB link is
its only other power source. The open question "what does `vin` read with
no input" is therefore answered: about 0.1 V.

**[INFERENCE]** `dc5v` is on the input side, since it reads 0.137 V without
input and about 5.05 V with it. It is not USB-A VBUS.

### 0x35 BASIC_SET

Byte 0 is the sub-operation in the high nibble, ORed with the preset
(0–9) in the low nibble.

| Byte 0 | N | Meaning |
|---|---|---|
| `0x80` | 1 | read the active (volatile) setpoint |
| `0x0n` | 1 | read stored preset n |
| `0x2n` | 10 | write the output state and volatile V/I. **OVP/OCP bytes are ignored**, so the driver sends 0, as the DLL does. |
| `0x6n` | 10 | save preset n, including OVP/OCP. The DLL refuses n = 0. |
| `0xAn` | 10 | make preset n active. The DLL refuses n = 0. |

The 10-byte layout is `index u8, state u8, vo_set u16 mV, io_set u16 mA,
ovp u16 mV, ocp u16 mA`. A write is answered with a 1-byte `01`.

**[HW] findings**
- **Vset is capped at `vo_max`.** With no input, writing 5.000 V read back
  0.060 V. The ACK is still `01`, so the only way to detect the cap is a
  readback. The bridge reports it as `-221`.
- **Output ON is refused under UVP.** The ACK is `01` but the state reads
  back 0, matching the manual: "forbidden to turn on the output in the UVP
  state".
- `0x6n` save followed by `0xAn` recall moves OVP/OCP as expected. A recall
  loads the preset's *stored* V/I. Saving the active V/I would overwrite the
  stored V with the capped value (2.000 V became 0.060 V), so
  `set_protection()` re-saves the preset's own stored V/I.
- The unit booted in preset 0 with stored `12.000 V / 2.000 A / ON`,
  `OVP 22 V / OCP 3 A`. Presets 1–9 held the factory ladder
  (2 V/1 A … 10 V/5 A, OVP 30.5 V, OCP 5.05 A), matching kapouchima's list.

**Reported by others, not yet seen here (output never energised)**
- The firmware switches the output **on** by itself when you leave preset 0
  with `0xAn` (vicon issue #17). `recall_preset()` therefore turns the
  output off before and after.
- takustaqu reports an ACKed write that doesn't move the output ("re-latch").
  Writing the value +1 mV and then the target recovers it.
- The DP100 keeps separate volatile V/I in RAM for each preset until reboot
  (vicon issue #40).

### 0x40 SYSTEM_INFO

A read with N = 0 returns 8 bytes. Firmware below V1.3 returns 6 bytes.
A write sends the same 8 bytes and is answered with `01`.

| Off | Type | Field | Range |
|---|---|---|---|
| 0 | u16 | OTP | °C, 50–80 |
| 2 | u16 | OPP | 0.1 W, 0–1050 |
| 4 | u8 | backlight | 0–4 |
| 5 | u8 | beeper volume | 0–4 |
| 6 | u8 | reverse-connection protection | 0/1 |
| 7 | u8 | output on at power-up | 0/1 |

**[HW]** Read `80 °C, 60.0 W, 2, 2, 1, 1`, then wrote back the same values
(ACK `01`).

## Timing

| | Value | Basis |
|---|---|---|
| Reply timeout | 300 ms, 3 attempts | dp100-cli |
| Inter-frame gap | 10 ms | The ESP32 WebApp polls at 100 Hz |
| Settle after write | 100 ms | dp100-cli, ESP32 WebApp |
| 0x30 round trip | **11.3 ms** **[HW]** (Windows, 50-frame mean) | |
| 0x30 + 0x35 round trip | **23.6 ms** **[HW]** | |

## Specifications (manual V1.2)

| Item | Value |
|---|---|
| Input | USB-C, DC 5–32 V (absolute 4.8–36 V; UVLO below 4.8 V), PD/QC |
| Output | 0–30 V, 0–5 A, 100 W. Buck only, so Vin must exceed Vout. |
| Setting resolution | 10 mV, 1 mA |
| Setting accuracy | V ≤0.1 % ± 5 mV, I ≤0.1 % ± 3 mA |
| Readback accuracy | Vout ≤0.1 % ± 10 mV, Iout ≤0.1 % ± 5 mA, Vin ≤0.2 % ± 10 mV |
| Ripple | ≤10 mVp-p |
| Protections | OVP 0–30.5 V, OCP 0–5.05 A (per preset), OPP 0–105 W, OTP 50–80 °C, reverse, UVP |
| Presets | 10 (0–9); 0 is reserved for the PC link |
