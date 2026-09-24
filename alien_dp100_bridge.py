"""
alien_dp100_bridge.py  —  SCPI-over-TCP bridge for the ALIENTEK DP100

Runs a raw-socket SCPI server (newline-terminated, like any LAN instrument on
port 5025).  EEZ Studio, pyvisa (TCPIP::host::port::SOCKET), netcat or a test
harness connect and speak standard SCPI; the bridge drives the DP100 over USB
HID through alien_dp100_driver.py.

Deployment modes
────────────────
  Workstation (Windows), DP100 on this machine's USB:
      python alien_dp100_bridge.py --host 127.0.0.1
  LAN server (RPi), reachable by the workstation:
      python3 alien_dp100_bridge.py --port /dev/alien-dp100 --host 0.0.0.0 --tcp-port 5026

Command set
───────────
Modelled on the Keysight E36100B (single-output bench supply, full SCPI-1999
tree, 10 save slots = the DP100's 10 presets), with SCPI-99 / R&S / EEZ BB3
forms where the E36100B is silent.  Full reference with sources:
docs/scpi-reference.md.  Summary (long form; short form = capitals):

  *IDN? *RST *CLS *ESE[?] *ESR? *SRE[?] *STB? *OPC[?] *WAI *TST? *SAV *RCL
  [SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude] <NRf>|MIN|MAX|DEF  (and ?)
  [SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude] <NRf>|MIN|MAX|DEF  (and ?)
  [SOURce:]VOLTage:PROTection[:LEVel] <NRf>|MIN|MAX|DEF  (and ?)     OVP of active preset
  [SOURce:]CURRent:PROTection[:LEVel] <NRf>|MIN|MAX|DEF  (and ?)     OCP of active preset
  [SOURce:]POWer:PROTection[:LEVel]   <NRf>|MIN|MAX|DEF  (and ?)     OPP (global)
  [SOURce:]{VOLTage|CURRent|POWer}:PROTection:STATe?  → 1 (always armed)
  [SOURce:]{VOLTage|CURRent|POWer}:PROTection:TRIPped?
  [SOURce:]{VOLTage|CURRent|POWer}:PROTection:CLEar
  APPLy <v>[,<i>]  /  APPLy?
  OUTPut[:STATe] ON|OFF  (and ?)          OUTPut:MODE?  → CV|CC|OFF|NOIN
  OUTPut:PROTection:CLEar
  MEASure[:SCALar][:VOLTage][:DC]?  MEASure[:SCALar]:CURRent[:DC]?  MEASure[:SCALar]:POWer[:DC]?
  FETCh[:SCALar][:VOLTage][:DC]?    FETCh[:SCALar]:CURRent[:DC]?    FETCh[:SCALar]:POWer[:DC]?
  SYSTem:MEASure[:SCALar][:VOLTage][:DC]? [INPut|VOMax|USB]            Vin / max Vout / 5 V rail
  SYSTem:MEASure[:SCALar]:TEMPerature[:THERmistor][:DC]? [1|2]
  SYSTem:TEMPerature:PROTection[:HIGH][:LEVel] <NRf>|MIN|MAX|DEF (and ?)   OTP 50–80 °C
  SYSTem:TEMPerature:PROTection:TRIPped?
  SYSTem:BEEPer:VOLume, SYSTem:DISPlay:BRIGhtness, SYSTem:RPRotection[:STATe],
  OUTPut:PON:STATe (auto-output at power-on)
  SYSTem:ERRor[:NEXT]? :COUNt? :ALL?   SYSTem:VERSion?   SYSTem:REMote|LOCal|RWLock
  MEMory:NSTates?   STATus:QUEStionable|OPERation ...   STATus:PRESet
  LOG:STARt "<path>"[,<interval s>[,<duration s>]]   LOG:STOP   LOG:STATe?     (bridge-side CSV)

Every MEASure query in one program message is answered from ONE device read,
so "MEAS:VOLT?;CURR?;POW?;:OUTP?;:STAT:QUES:COND?" is one TCP round trip and
the values are mutually consistent — the SCPI way of doing what eez-ea-ps2k
needed MEAS:BOTH? for.

Status registers (one layout for every bridge in this family; Keysight E36100B/EL30000):
  QUEStionable  bit0 OV  bit1 OC  bit3 OP  bit4 OT  bit9 UVP/no input  bit10 REP (reverse)
                bit12 DP100 not connected
  OPERation     bit8 CV  bit10 CC   (set only while the output is on)
"""

__version__ = '1.0.0'

import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alien_dp100_driver as drv
from alien_dp100_driver import AlienDp100, Dp100Error
from scpi_core import ScpiEngine, ScpiError, num, boolean, choice, string, nparams, serve_tcp

_RECONNECT_COOLDOWN = 5.0     # s between reconnect attempts
_WATCHDOG_INTERVAL  = 2.0     # s — also latches status and refreshes the FETCh cache

MANUFACTURER = 'ALIENTEK'

QUES_OV, QUES_OC, QUES_OP, QUES_OT = 0x01, 0x02, 0x08, 0x10
QUES_UVP, QUES_REP, QUES_LINK = 0x200, 0x400, 0x1000
OPER_CV, OPER_CC = 0x100, 0x400
_FAULT_BITS = {'OVP': QUES_OV, 'OCP': QUES_OC, 'OPP': QUES_OP, 'OTP': QUES_OT,
               'UVP': QUES_UVP, 'REP': QUES_REP}


NAN = '+9.91000000E+37'       # SCPI-99 vol.1 §7.2.1.5 "not a number"


def nr3(x: float) -> str:
    """Keysight numeric response format: +1.20000000E+01."""
    return f'{x:+.8E}'


class Dp100Bridge:
    def __init__(self, port: str):
        self.ps = AlienDp100(port)
        self.lock = threading.Lock()
        self._idn = f'{MANUFACTURER},DP100,0,0.0'
        self._last_reconnect_attempt = 0.0
        self._snap: dict | None = None      # one device read per program message
        self._fetch: dict | None = None     # last reading (FETCh? / status)
        self.eng = ScpiEngine(idn=lambda: self._idn, reset=self._rst,
                              self_test=self._tst,
                              ques_condition=self._ques, oper_condition=self._oper)
        self.commands: list = []            # (pattern, has_set, has_query) — for docs/SDL
        self._register()

    # ── Connection management (same two-tier model as eez-ea-ps2k) ─────────────

    def connect(self) -> bool:
        try:
            self.ps.connect()
        except (Dp100Error, OSError) as exc:
            print(f'[Bridge] DP100 not available: {exc} - will retry', flush=True)
            return False
        self._on_connected()
        return True

    def _on_connected(self):
        i = self.ps.info
        self._idn = f'{MANUFACTURER},{i["model"].replace("ATK-", "")},{i["serial"]},{i["fw_ver"]}'
        print(f'[Bridge] Connected: {i["model"]}  HW {i["hw_ver"]}  FW {i["fw_ver"]}  '
              f'SN {i["serial"]}  ({self.ps._dev.path})', flush=True)

    def _reconnect(self) -> bool:
        now = time.monotonic()
        if now - self._last_reconnect_attempt < _RECONNECT_COOLDOWN:
            return False
        self._last_reconnect_attempt = now
        try:
            self.ps.connect()
        except (Dp100Error, OSError) as exc:
            print(f'[Bridge] Reconnect failed: {exc}', flush=True)
            return False
        self._on_connected()
        return True

    def start_watchdog(self):
        threading.Thread(target=self._watchdog_loop, name='Dp100Watchdog', daemon=True).start()
        print(f'[Bridge] Watchdog started (interval {_WATCHDOG_INTERVAL:.0f}s)', flush=True)

    def _watchdog_loop(self):
        """Reconnects when idle, and keeps FETCh cache + status event latches
        current even when no client is polling."""
        while True:
            time.sleep(_WATCHDOG_INTERVAL)
            with self.lock:
                if not self.ps.is_connected:
                    self._reconnect()
                    continue
                try:
                    self._snap = self._fetch = self.ps.get_actual()
                    self.eng.sample_status()
                except Dp100Error:
                    pass

    def disconnect(self):
        self.ps.disconnect()

    # ── Dispatch ─────────────────────────────────────────────────────────────

    def dispatch(self, line: str) -> str:
        """Execute one program message; returns the response ('' = none)."""
        self._snap = None
        return self.eng.execute(line)

    def _dev(self) -> AlienDp100:
        if not self.ps.is_connected and not self._reconnect():
            raise ScpiError(-241, 'DP100 not connected')
        return self.ps

    def _reading(self) -> dict:
        if self._snap is None:
            try:
                self._snap = self._dev().get_actual()
            except Dp100Error as exc:
                raise ScpiError(-240, str(exc))
            self._fetch = self._snap
        return self._snap

    def _setp(self) -> dict:
        try:
            return self._dev().get_setpoints()
        except Dp100Error as exc:
            raise ScpiError(-240, str(exc))

    def _sys(self) -> dict:
        try:
            return self._dev().get_system()
        except Dp100Error as exc:
            raise ScpiError(-240, str(exc))

    # ── Status conditions ──────────────────────────────────────────────────────

    # Condition callbacks read the device (once per program message, shared
    # with MEASure).  scpi_core swallows their exceptions, so a status query
    # with the DP100 unplugged leaves the last latched value in place.
    def _ques(self) -> int:
        if not self.ps.is_connected:
            return QUES_LINK
        return _FAULT_BITS.get(self._reading()['fault'], 0)

    def _oper(self) -> int:
        d = self._reading()
        if not d['on']:
            return 0
        return OPER_CV if d['mode'] == 'CV' else OPER_CC if d['mode'] == 'CC' else 0

    # ── Actions shared by several commands ─────────────────────────────────────

    def _apply(self, v=None, i=None, on=None):
        """Write setpoints and verify the readback.  The DP100 silently caps
        Vset at vo_max (≈ Vin − 0.5 V) and refuses output ON under UVP — both
        observed on hardware — so a mismatch is reported, not swallowed."""
        try:
            r = self._dev().configure(v, i, on)
        except Dp100Error as exc:
            raise ScpiError(-240, str(exc))
        if v is not None and abs(r['v_set'] - v) > 0.0105:
            raise ScpiError(-221, f'voltage limited to {r["v_set"]:.3f} V by input (Vo_max)')
        if i is not None and abs(r['i_set'] - i) > 0.0015:
            raise ScpiError(-221, f'current set to {r["i_set"]:.3f} A')
        if on is not None and r['on'] != on:
            raise ScpiError(-221, 'output state refused by device (UVP / fault / no input)')

    def _rst(self):
        # E36100B *RST: output OFF, V = 0, I = MAX.  Presets, OVP/OCP and the
        # error queue are untouched (SCPI-99 vol.1 §4.1.3.2).
        self._apply(0.0, drv.I_MAX, False)

    def _tst(self) -> int:
        try:
            self._dev().get_info()
            return 0
        except (Dp100Error, ScpiError):
            self.eng.push_error(-330, 'Self-test failed;DP100 not responding')
            return 1

    def _protect(self, ovp=None, ocp=None):
        try:
            self._dev().set_protection(ovp, ocp)
        except Dp100Error as exc:
            raise ScpiError(-221 if 'preset' in str(exc) else -240, str(exc))

    def _clear_trip(self):
        """A DP100 fault turns the output off and latches work_st until the
        output is toggled (jjcarrier/vicon: off → 150 ms → on).  Clearing here
        only forces the output off, re-arming the next OUTP ON."""
        self._apply(on=False)

    # ── Command table ────────────────────────────────────────────────────────────

    def _add(self, pattern, set=None, query=None):
        self.eng.add(pattern, set=set, query=query)
        self.commands.append((pattern, set is not None, query is not None))

    def _register(self):
        a = self._add

        def level_query(get, lo, hi, default=None):
            def q(p):
                nparams(p, 0, 1)
                if p:
                    return nr3(num(p[0], lo(), hi(), default))
                return nr3(get())
            return q

        vmax = lambda: drv.V_MAX
        # ── Source ──
        a('[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]',
          set=lambda p: (nparams(p, 1), self._apply(v=num(p[0], 0, drv.V_MAX, 0.0, 'V'))),
          query=level_query(lambda: self._setp()['v_set'], lambda: 0, vmax, 0.0))
        a('[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude]',
          set=lambda p: (nparams(p, 1), self._apply(i=num(p[0], 0, drv.I_MAX, drv.I_MAX, 'A'))),
          query=level_query(lambda: self._setp()['i_set'], lambda: 0, lambda: drv.I_MAX, drv.I_MAX))
        a('[SOURce:]VOLTage:PROTection[:LEVel]',
          set=lambda p: (nparams(p, 1), self._protect(ovp=num(p[0], 0, drv.OVP_MAX, drv.OVP_MAX, 'V'))),
          query=level_query(lambda: self._setp()['ovp'], lambda: 0, lambda: drv.OVP_MAX, drv.OVP_MAX))
        a('[SOURce:]CURRent:PROTection[:LEVel]',
          set=lambda p: (nparams(p, 1), self._protect(ocp=num(p[0], 0, drv.OCP_MAX, drv.OCP_MAX, 'A'))),
          query=level_query(lambda: self._setp()['ocp'], lambda: 0, lambda: drv.OCP_MAX, drv.OCP_MAX))
        a('[SOURce:]POWer:PROTection[:LEVel]',
          set=lambda p: (nparams(p, 1), self._sysset(opp=num(p[0], 0, drv.OPP_MAX, drv.OPP_MAX, 'W'))),
          query=level_query(lambda: self._sys()['opp'], lambda: 0, lambda: drv.OPP_MAX, drv.OPP_MAX))

        for word, fault in (('VOLTage', 'OVP'), ('CURRent', 'OCP'), ('POWer', 'OPP')):
            a(f'[SOURce:]{word}:PROTection:STATe', set=self._fixed_on, query=lambda p: '1')
            a(f'[SOURce:]{word}:PROTection:TRIPped',
              query=lambda p, f=fault: str(int(self._reading()['fault'] == f)))
            a(f'[SOURce:]{word}:PROTection:CLEar', set=lambda p: (nparams(p, 0), self._clear_trip()))

        def apply_set(p):
            nparams(p, 1, 2)
            v = num(p[0], 0, drv.V_MAX, 0.0, 'V')
            i = num(p[1], 0, drv.I_MAX, drv.I_MAX, 'A') if len(p) > 1 else None
            self._apply(v, i)

        def apply_query(p):
            s = self._setp()
            return f'{nr3(s["v_set"])},{nr3(s["i_set"])}'
        a('APPLy', set=apply_set, query=apply_query)

        # ── Output ──
        a('OUTPut[:STATe]', set=lambda p: (nparams(p, 1), self._apply(on=boolean(p[0]))),
          query=lambda p: str(int(self._setp()['on'])))
        a('OUTPut:MODE', query=lambda p: self._reading()['mode'])
        a('OUTPut:PROTection:CLEar', set=lambda p: (nparams(p, 0), self._clear_trip()))
        a('OUTPut:PON:STATe', set=lambda p: (nparams(p, 1), self._sysset(auto_output=boolean(p[0]))),
          query=lambda p: str(int(bool(self._sys()['auto_output']))))

        # ── Measure / fetch ──
        # A reading that cannot be obtained returns 9.91E+37 (SCPI-99 NaN) AND
        # queues the error, instead of the no-reply a failed query normally
        # gives — so a polling client (EEZ Studio Live) never stalls on
        # timeouts while the DP100 is unplugged.
        def meas(src, key):
            def q(p):
                k = key(p) if callable(key) else key
                try:
                    return nr3(src()[k])
                except ScpiError as e:
                    self.eng.push_error(e.code, e.text)
                    return NAN
            return q

        for root, src in (('MEASure', self._reading), ('FETCh', self._fetched)):
            a(f'{root}[:SCALar][:VOLTage][:DC]', query=meas(src, 'v'))
            a(f'{root}[:SCALar]:CURRent[:DC]', query=meas(src, 'i'))
            a(f'{root}[:SCALar]:POWer[:DC]', query=meas(src, 'p'))

        # ── System: internal measurements, OTP, settings ──
        vsel = {'INPut': 'vin', 'VOMax': 'vo_max', 'USB': 'dc5v'}
        a('SYSTem:MEASure[:SCALar][:VOLTage][:DC]',
          query=meas(self._reading, lambda p: choice(p[0], vsel) if p else 'vin'))
        a('SYSTem:MEASure[:SCALar]:TEMPerature[:THERmistor][:DC]',
          query=meas(self._reading, lambda p: choice(p[0], {'1': 'temp1', '2': 'temp2'})
                     if p else 'temp1'))
        a('SYSTem:TEMPerature:PROTection[:HIGH][:LEVel]',
          set=lambda p: (nparams(p, 1), self._sysset(otp=int(round(
              num(p[0], drv.OTP_MIN, drv.OTP_MAX, drv.OTP_MAX, 'CEL'))))),
          query=level_query(lambda: float(self._sys()['otp']), lambda: drv.OTP_MIN,
                            lambda: drv.OTP_MAX, drv.OTP_MAX))
        a('SYSTem:TEMPerature:PROTection:TRIPped',
          query=lambda p: str(int(self._reading()['fault'] == 'OTP')))
        a('SYSTem:BEEPer:VOLume', set=lambda p: (nparams(p, 1), self._sysset(volume=int(num(p[0], 0, 4, 2)))),
          query=lambda p: str(self._sys()['volume']))
        a('SYSTem:DISPlay:BRIGhtness',
          set=lambda p: (nparams(p, 1), self._sysset(backlight=int(num(p[0], 0, 4, 2)))),
          query=lambda p: str(self._sys()['backlight']))
        a('SYSTem:RPRotection[:STATe]',
          set=lambda p: (nparams(p, 1), self._sysset(rev_protect=boolean(p[0]))),
          query=lambda p: str(int(bool(self._sys()['rev_protect']))))
        # The DP100 locks its own panel while a PC holds the link; these exist so
        # vendor-agnostic scripts (Keysight/R&S/Rigol all have them) don't error.
        for word in ('REMote', 'LOCal', 'RWLock'):
            a(f'SYSTem:{word}', set=lambda p: nparams(p, 0))
        a('SYSTem:INFormation', query=lambda p: '"' + json.dumps(self._info()).replace('"', "'") + '"')

        # ── Memory (presets 1–9; preset 0 is reserved by the DP100 for the PC link) ──
        a('MEMory:NSTates', query=lambda p: '10')

        # ── Bridge-side CSV logging (vendor extension, same model as eez-ea-ps2k) ──
        a('LOG:STARt', set=self._log_start)
        a('LOG:STOP', set=lambda p: self.ps.stop_logging())
        a('LOG:STATe', query=lambda p: str(int(self.ps.logging)))

        # *SAV / *RCL — DP100 presets 1–9 (preset 0 is reserved for the PC link)
        def preset_n(p) -> int:
            nparams(p, 1)
            n = int(num(p[0], 0, 9))
            if n == 0:
                raise ScpiError(-222, 'preset 0 is reserved by the DP100')
            return n

        def sav(p):
            n = preset_n(p)
            s = self._setp()
            try:
                self._dev().save_preset(n, s['v_set'], s['i_set'], s['ovp'], s['ocp'])
            except Dp100Error as exc:
                raise ScpiError(-240, str(exc))

        def rcl(p):
            n = preset_n(p)
            try:
                self._dev().recall_preset(n)
            except Dp100Error as exc:
                raise ScpiError(-240, str(exc))

        self.eng.add_common('*SAV', sav)
        self.eng.add_common('*RCL', rcl)
        self.eng.add_common('*OPT?', lambda p: '0')

    def _fixed_on(self, p):
        nparams(p, 1)
        if not boolean(p[0]):
            raise ScpiError(-224, 'DP100 protections cannot be disabled')

    def _fetched(self) -> dict:
        if self._fetch is None:
            raise ScpiError(-230, 'Data corrupt or stale;no reading yet')
        return self._fetch

    def _sysset(self, **kw):
        try:
            self._dev().set_system(**kw)
        except Dp100Error as exc:
            raise ScpiError(-240, str(exc))

    def _info(self) -> dict:
        d = dict(self.ps.info)
        d.update(v_max=drv.V_MAX, i_max=drv.I_MAX, ovp_max=drv.OVP_MAX, ocp_max=drv.OCP_MAX,
                 opp_max=drv.OPP_MAX, bridge=__version__)
        return d

    def _log_start(self, p):
        nparams(p, 1, 3)
        path = string(p[0])
        interval = num(p[1], 0.05, 3600, 0.5, 'S') if len(p) > 1 else 0.5
        duration = num(p[2], 0, 1e7, 0, 'S') if len(p) > 2 else 0
        try:
            self.ps.start_logging(path, interval, duration or None)
        except (RuntimeError, OSError) as exc:
            raise ScpiError(-221, str(exc))


# ── SDL generation (EEZ Studio command catalogue, generated so it cannot drift) ─

def write_sdl(bridge: Dp100Bridge, path: str, friendly: str):
    from xml.sax.saxutils import quoteattr
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<ScpiDefinition xmlns="http://www.agilent.com/schemas/SCPIDL/2008" documentVersion="1.0" '
             f'friendlyName={quoteattr(friendly)} schemaVersion="1.2" '
             'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
             'xsi:schemaLocation="http://www.agilent.com/schemas/SCPIDL/2008 ScpiDefinitionLanguage.xsd">',
             '    <SubsystemNode mnemonic="*">']
    for m in ('IDN?', 'RST', 'CLS', 'ESE', 'ESE?', 'ESR?', 'SRE', 'SRE?', 'STB?', 'OPC', 'OPC?',
              'WAI', 'TST?', 'SAV', 'RCL', 'OPT?'):
        q = m.endswith('?')
        lines.append(f'        <CommandNode mnemonic="{m.rstrip("?")}"' + (' isQuery="true"/>' if q else '/>'))
    lines.append('    </SubsystemNode>')
    for pattern, has_set, has_query in bridge.commands:
        if has_set:
            lines.append(f'    <CommandNode mnemonic={quoteattr(pattern)}/>')
        if has_query:
            lines.append(f'    <QueryNode mnemonic={quoteattr(pattern)}/>')
    lines.append('</ScpiDefinition>')
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    print(f'Wrote {path} ({len(bridge.commands)} command patterns)')


def main():
    parser = argparse.ArgumentParser(description='SCPI-over-TCP bridge for the ALIENTEK DP100',
                                     formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument('--port', '-s', default='auto', metavar='DEV',
                        help="HID device: 'auto' (by VID:PID), /dev/alien-dp100, /dev/hidrawN, "
                             'or a Windows HID path')
    parser.add_argument('--tcp-port', '-p', type=int, default=5026, metavar='PORT',
                        help='TCP port to listen on')
    parser.add_argument('--host', default='0.0.0.0', metavar='ADDR',
                        help='Bind address (0.0.0.0 = all interfaces, 127.0.0.1 = local only)')
    parser.add_argument('--write-sdl', metavar='FILE', help='Write the EEZ Studio .sdl and exit')
    args = parser.parse_args()

    bridge = Dp100Bridge(args.port)
    if args.write_sdl:
        write_sdl(bridge, args.write_sdl, 'ALIENTEK DP100')
        return

    print(f'[Bridge] ALIENTEK DP100 SCPI bridge  v{__version__}')
    print(f'[Bridge] HID device   : {args.port}')
    print(f'[Bridge] TCP address  : {args.host}:{args.tcp_port}\n', flush=True)
    bridge.connect()          # not fatal: the watchdog keeps retrying
    bridge.start_watchdog()
    serve_tcp(bridge, args.host, args.tcp_port)


if __name__ == '__main__':
    main()
