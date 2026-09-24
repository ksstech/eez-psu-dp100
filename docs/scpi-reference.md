# DP100 bridge — SCPI command reference

Every command `alien_dp100_bridge.py` implements, and why the set has this
shape. The command catalogue EEZ Studio shows (`eezstudio/alien_dp100.sdl`)
is generated from the same table, so the two cannot drift.

Written for engineers scripting the DP100 over the LAN (EEZ Studio, pyvisa,
test rigs) and for whoever maintains the bridge.

## Why this command set

**Primary model: Keysight E36100B** (Operating & Service Guide E36100-90002,
Ed. 4, Apr 2021, SCPI chapter). It was chosen because:
- It is the same class of instrument: single output, compact, no channel
  selection.
- It implements the SCPI-1999 tree in full: long and short forms, optional
  `[SOURce:]`, `MIN|MAX` on every numeric, `PROTection:TRIPped?/:CLEar`,
  standard error codes in a 20-deep queue, and the STATus subsystem.
- It has **10 save slots (`*SAV`/`*RCL` 0–9)**, which map one-to-one onto
  the DP100's 10 presets.

Where the E36100B is silent, the gaps are filled as follows:

| Topic | Form used | Authority |
|---|---|---|
| OPP | `[SOURce:]POWer:PROTection…` | SCPI-99 §19.15.8; R&S NGL/NGE/NGP; EEZ BB3 |
| OCP threshold | `[SOURce:]CURRent:PROTection[:LEVel]` | SCPI-99 §19.5.8.1; Rigol DP800 |
| Power readback | `MEASure[:SCALar]:POWer[:DC]?` | R&S NGL, Keithley 2230G, EEZ BB3 |
| FETCh | cached reading, no device I/O | SCPI-99 vol. 2 §3.2; Keithley 2200 |
| Vin / temperature | `SYSTem:MEASure…` | EEZ BB3 §5.18.65–66 (EEZ Studio's own instrument family). No SCPI standard exists. |
| OTP | `SYSTem:TEMPerature:PROTection…` | EEZ BB3 §5.18.85–89 |
| CV/CC query | `OUTPut:MODE?` | Rigol DP800 `:OUTPut:MODE?` |

The comparison of 11 vendors behind these choices was researched on
2026-09-23. It covered Keysight, R&S, Rigol, Siglent, Keithley, B&K,
Aim-TTi, EEZ and SCPI-99 itself.

## Conventions

| Item | Behaviour |
|---|---|
| Transport | Raw TCP, port **5026**. Messages end with LF; CR LF is accepted. A message with no newline is dispatched after 100 ms. |
| Headers | Long or short form, case-insensitive; `[...]` nodes are optional. `;` chains commands, and a following header is relative to the previous one's path (`MEAS:VOLT?;CURR?`). `;:` returns to the root. |
| Numbers in | NRf with optional suffix: `12`, `12.0`, `1.2E1`, `500mV`, `1.5A`, `MIN`, `MAX`, `DEF`. Out of range → `-222`, **never clamped**. |
| Numbers out | NR3, Keysight format: `+1.20000000E+01` |
| Booleans | in `ON|OFF|1|0`; out `1|0` |
| Commands | produce **no** response; errors go to the queue |
| Queries | one response line; results of chained queries are joined with `;` |
| Unavailable measurement | `+9.91000000E+37` (SCPI NaN) **and** an error in the queue, so polling never stalls |
| Other failed query | no response (standard SCPI) plus an error in the queue |
| Coherence | every `MEASure` in one message comes from **one** DP100 reading |

## Commands

### IEEE 488.2 common

| Command | Behaviour |
|---|---|
| `*IDN?` | `ALIENTEK,DP100,<serial>,<firmware>`, e.g. `ALIENTEK,DP100,05274005,1.5`. The serial is the 8 hex digits the vendor software shows. |
| `*RST` | Output OFF, V = 0, I = MAX (the E36100B *RST table). Presets, OVP/OCP and the error queue are untouched. |
| `*CLS` | Clears the error queue, ESR and STATus event registers |
| `*ESE <n>` / `*ESE?`, `*ESR?`, `*SRE <n>` / `*SRE?`, `*STB?` | Standard registers. ESR bits: 0 OPC, 2 QYE, 3 DDE, 4 EXE, 5 CME, 7 PON. |
| `*OPC`, `*OPC?`, `*WAI` | Execution is sequential, so `*OPC?` returns `1` |
| `*TST?` | `0` if the DP100 answers, else `1` plus `-330` |
| `*SAV <1-9>` | Store the active V, I, OVP and OCP in DP100 preset n (non-volatile) |
| `*RCL <1-9>` | Make preset n active. **The output is turned off** (see the protocol notes on vicon issue #17). |
| `*OPT?` | `0` |

`*SAV 0` / `*RCL 0` → `-222`: preset 0 is reserved by the DP100 for the PC link.

### Source

| Command | Range | *RST / DEF | Notes |
|---|---|---|---|
| `[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude] <V>` | 0–30 | 0 | Capped by the input (`SYST:MEAS? VOM`); a cap is reported as `-221` |
| `[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude] <A>` | 0–5 | 5 | Current limit (CC point) |
| `[SOURce:]VOLTage:PROTection[:LEVel] <V>` | 0–30.5 | 30.5 | OVP of the **active preset**; preset 1–9 must be active (`-221` otherwise). Rewrites the preset and re-selects it, so the output is briefly off. |
| `[SOURce:]CURRent:PROTection[:LEVel] <A>` | 0–5.05 | 5.05 | OCP, same mechanism |
| `[SOURce:]POWer:PROTection[:LEVel] <W>` | 0–105 | 105 | OPP, global (system block) |
| `[SOURce:]{VOLTage\|CURRent\|POWer}:PROTection:STATe` | | 1 | Always armed: `OFF` → `-224`; the query returns `1` |
| `[SOURce:]{VOLTage\|CURRent\|POWer}:PROTection:TRIPped?` | | | `1` while the DP100 reports that fault |
| `[SOURce:]{VOLTage\|CURRent\|POWer}:PROTection:CLEar` | | | Forces the output off, re-arming the next `OUTP ON` **[untested]** |
| `APPLy <V>[,<A>]` / `APPLy?` | | | Sets V (and I); the query returns `<V>,<A>` |

Every level query also accepts `MIN|MAX|DEF`, e.g. `VOLT? MAX` →
`+3.00000000E+01`.

### Output

| Command | Notes |
|---|---|
| `OUTPut[:STATe] ON\|OFF` / `?` | Refused under UVP or a fault → `-221` |
| `OUTPut:MODE?` | `CV`, `CC`, `OFF` (output disabled) or `NOIN` (no input / UVP) |
| `OUTPut:PROTection:CLEar` | as `…:PROTection:CLEar` |
| `OUTPut:PON:STATe ON\|OFF` / `?` | Output on at power-up (DP100 "auto output") |

### Measurement

| Command | Returns |
|---|---|
| `MEASure[:SCALar][:VOLTage][:DC]?` | output voltage, V (fresh read) |
| `MEASure[:SCALar]:CURRent[:DC]?` | output current, A |
| `MEASure[:SCALar]:POWer[:DC]?` | V × I, W (computed; the DP100 doesn't transmit power) |
| `FETCh[:SCALar]…` (same three) | last reading, no USB traffic; refreshed every 2 s by the watchdog. `-230` before the first reading. |
| `SYSTem:MEASure[:SCALar][:VOLTage][:DC]? [INPut\|VOMax\|USB]` | input voltage (default), maximum achievable Vout, 5 V rail |
| `SYSTem:MEASure[:SCALar]:TEMPerature[:THERmistor][:DC]? [1\|2]` | internal temperature sensor 1 (default) or 2, °C |

### System

| Command | Notes |
|---|---|
| `SYSTem:ERRor[:NEXT]?` | `<code>,"<text>[;<detail>]"`; empty: `+0,"No error"` |
| `SYSTem:ERRor:ALL?`, `SYSTem:ERRor:COUNt?` | |
| `SYSTem:VERSion?` | `1999.0` |
| `SYSTem:TEMPerature:PROTection[:HIGH][:LEVel] <°C>` / `?` | OTP, 50–80 |
| `SYSTem:TEMPerature:PROTection:TRIPped?` | |
| `SYSTem:BEEPer:VOLume <0-4>` / `?`, `SYSTem:DISPlay:BRIGhtness <0-4>` / `?` | |
| `SYSTem:RPRotection[:STATe] ON\|OFF` / `?` | reverse-connection protection |
| `SYSTem:REMote`, `SYSTem:LOCal`, `SYSTem:RWLock` | Accepted as no-ops. The DP100 locks its own panel while the PC link is open (manual §4.2). |
| `SYSTem:INFormation?` | quoted JSON-like string: model, versions, serial, limits, bridge version |
| `MEMory:NSTates?` | `10` |

### Status

| Command | |
|---|---|
| `STATus:QUEStionable[:EVENt]?`, `:CONDition?`, `:ENABle`, `:PTRansition`, `:NTRansition` | |
| `STATus:OPERation[:EVENt]?`, `:CONDition?`, `:ENABle`, `:PTRansition`, `:NTRansition` | |
| `STATus:PRESet` | |

| Register | Bit | Value | Meaning |
|---|---|---|---|
| QUES | 0 | 1 | OVP tripped |
| QUES | 1 | 2 | OCP tripped |
| QUES | 3 | 8 | OPP tripped |
| QUES | 4 | 16 | OTP tripped |
| QUES | 9 | 512 | UVP / no input |
| QUES | 10 | 1024 | reverse connection |
| QUES | 12 | 4096 | DP100 not connected to the bridge |
| OPER | 8 | 256 | output on, CV |
| OPER | 10 | 1024 | output on, CC |

Bits 0/1/3/4 and OPER 8/10 follow the Keysight E36100B and EL30000 layout.
SCPI-99 vol. 4 would put CC/CV in QUES 0/1, but consistency won: both bridges
in this family (DP100 and EL15) share this map. Condition bits are sampled on
every status query and by the 2 s watchdog, which latches events even with
no client connected.

### Bridge-side logging (vendor extension)

| Command | |
|---|---|
| `LOG:STARt "<path>"[,<interval s>[,<duration s>]]` | CSV on the **bridge host**; interval ≥ 0.05 s; duration 0 = until stopped |
| `LOG:STOP`, `LOG:STATe?` | |

CSV columns: `timestamp, elapsed_s, vin, v, i, p, on, mode, fault, temp1, temp2`.

## Errors the bridge raises

| Code | When |
|---|---|
| `-102` | syntax, e.g. an empty parameter |
| `-104`, `-121`, `-131` | wrong data type, bad number, bad unit suffix |
| `-108`, `-109` | too many / missing parameters |
| `-113` | unknown header, or a query-only header used as a command |
| `-221` | Vset capped by the input; output refused (UVP/fault); OVP/OCP with preset 0 active |
| `-222` | value out of range; `*SAV/*RCL 0` or > 9 |
| `-224` | illegal value, e.g. `VOLT:PROT:STAT OFF` |
| `-230` | `FETCh` before any reading |
| `-240` | DP100 NACK / bad frame / timeout |
| `-241` | DP100 not connected |
| `-330` | `*TST?` failed |
| `-350` | queue overflow (20 deep) |
| `-363` | input line longer than 4096 bytes without a newline |
