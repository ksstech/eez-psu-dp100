"""
psu_dp100_driver.py  —  Driver for the ALIENTEK DP100 (ATK-MDP100) USB power supply

  0–30 V / 0–5 A / 100 W, single output, buck from a USB-C PD/QC or DC input.
  PC link: the USB-A port in USBD (device) mode, A-to-A cable — NOT the
  USB-C port, which is power input only (DP100 manual V1.2 §4.2).

Transport: USB HID, VID 0x2E3C PID 0xAF01, vendor usage page, 64-byte input
and output reports, no report IDs.  Standard library only:
  Linux   — /dev/hidrawN (or the udev symlink /dev/ate-psu-dp100) via os.read/os.write
  Windows — hid.dll + kernel32 via ctypes (overlapped I/O for timeouts)
No hidapi / pyhidapi dependency, so nothing to build on a Raspberry Pi or on
Windows-on-ARM (where hidapi has no wheel).

Protocol (all multi-byte fields little-endian):
  FB <func> <seq> <len> <data...> <crc16 lo> <crc16 hi>        host → device
  FA <func> <seq> <len> <data...> <crc16 lo> <crc16 hi>        device → host
  CRC-16/MODBUS (init 0xFFFF, poly 0xA001 reflected) over header+data.

  0x10 DEVICE_INFO   → name[16], hw/app/boot ver (÷10), run_area, sn[12], y/m/d
  0x30 BASIC_INFO    → vin, vout, iout, vo_max (mV/mA), t1, t2 (0.1 °C),
                       dc5v (mV), out_mode, work_st
  0x35 BASIC_SET     byte0 = sub-op | preset:
                       0x80 read active setpoint   0x0n read stored preset n
                       0x2n write active output state + V/I (volatile; OVP/OCP ignored)
                       0x6n save stored preset n (incl. OVP/OCP)   0xAn switch to preset n
  0x40 SYSTEM_INFO   read (len 0) and write (len 8): OTP °C, OPP 0.1 W,
                       backlight, volume, reverse-protect, auto-output
  0x11–0x15 are the firmware updater — this driver never sends them.

Primary references (full write-up and per-fact sources in docs/protocol.md):
  vendor ATK-DP100DLL(x64)_2.0.dll (disassembled), jjcarrier/vicon libdp100
  (MIT), AndySze/dp100-cli (MIT), DP100 user manual V1.2.

Platform: Linux (Raspberry Pi OS / Ubuntu), Windows.  Python 3.10+.
"""

import csv
import glob
import os
import struct
import sys
import threading
import time
from datetime import datetime

VID, PID = 0x2E3C, 0xAF01
REPORT_LEN = 64

# ── Protocol constants ────────────────────────────────────────────────────────

_TX, _RX = 0xFB, 0xFA

FN_DEVICE_INFO = 0x10
FN_BASIC_INFO  = 0x30
FN_BASIC_SET   = 0x35
FN_SYSTEM_INFO = 0x40
_FORBIDDEN     = range(0x11, 0x16)          # firmware-update opcodes

_SET_READ_ACTIVE = 0x80
_SET_WRITE       = 0x20
_SET_SAVE        = 0x60
_SET_USE         = 0xA0

OUT_MODES  = {0: 'CC', 1: 'CV', 2: 'OFF', 130: 'NOIN'}
WORK_STATE = {0: 'OK', 1: 'OVP', 2: 'OCP', 3: 'OPP', 4: 'OTP', 5: 'REP', 6: 'UVP'}

# Hardware limits (manual V1.2 table 1.1 and §5 menu ranges)
V_MAX, I_MAX         = 30.0, 5.0
OVP_MAX, OCP_MAX     = 30.5, 5.05
OPP_MAX              = 105.0
OTP_MIN, OTP_MAX     = 50, 80
PRESETS              = range(1, 10)         # preset 0 is reserved for the PC

_REPLY_TIMEOUT = 0.30     # s per attempt (dp100-cli uses 300 ms)
_RETRIES       = 3
_MIN_DELAY     = 0.010    # s between frames; ~100 Hz sequential polling is in use in the field
_SETTLE        = 0.10     # s after a write before reading back (dp100-cli, ESP32 app)


class Dp100Error(Exception):
    """Device returned an invalid/NACK frame, or a protocol violation occurred."""


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def build_frame(func: int, data: bytes = b'', seq: int = 0) -> bytes:
    if func in _FORBIDDEN:
        raise Dp100Error(f'Refusing to send firmware-update opcode 0x{func:02X}')
    body = bytes([_TX, func, seq & 0xFF, len(data)]) + bytes(data)
    return body + struct.pack('<H', crc16_modbus(body))


def parse_frame(report: bytes) -> tuple:
    """Return (func, data) from one IN report.  Parses by the length byte:
    the device leaves stale bytes from earlier replies after the CRC."""
    r = bytes(report)
    if r[:1] == b'\x00' and r[1:2] == bytes([_RX]):      # tolerate a report-ID byte
        r = r[1:]
    if len(r) < 6 or r[0] != _RX:
        raise Dp100Error(f'Bad reply header: {r[:8].hex(" ")}')
    n = r[3]
    if 4 + n + 2 > len(r):
        raise Dp100Error(f'Reply length {n} exceeds report')
    frame = r[:4 + n + 2]
    if crc16_modbus(frame[:-2]) != struct.unpack('<H', frame[-2:])[0]:
        raise Dp100Error(f'CRC mismatch: {frame.hex(" ")}')
    return frame[1], frame[4:4 + n]


# ── HID transports ────────────────────────────────────────────────────────────

class _LinuxHidraw:
    """Plain /dev/hidrawN I/O.  hidraw convention: first byte written is the
    report number, 0 for devices without numbered reports; usbhid strips it."""

    def __init__(self, path: str):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    @staticmethod
    def find() -> str | None:
        if os.path.exists('/dev/ate-psu-dp100'):
            return '/dev/ate-psu-dp100'
        tag = f'HID_ID=0003:{VID:08X}:{PID:08X}'
        for dev in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
            try:
                with open(os.path.join(dev, 'device', 'uevent')) as f:
                    if tag in f.read().upper():
                        return '/dev/' + os.path.basename(dev)
            except OSError:
                pass
        return None

    def flush(self):
        while True:
            try:
                if not os.read(self.fd, 256):
                    return
            except BlockingIOError:
                return

    def write(self, frame: bytes):
        os.write(self.fd, b'\x00' + frame.ljust(REPORT_LEN, b'\x00'))

    def read(self, timeout: float) -> bytes | None:
        import select
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None
        return os.read(self.fd, 256)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class _WindowsHid:
    """hid.dll / kernel32 via ctypes.  Reports are 65 bytes: [0x00][64]."""

    def __init__(self, path: str):
        import ctypes
        import ctypes.wintypes as wt
        self._c, self._wt = ctypes, wt
        self._k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._hid = ctypes.WinDLL('hid')
        self._k32.CreateFileW.restype = ctypes.c_void_p
        self._k32.CreateEventW.restype = ctypes.c_void_p
        self.path = path
        h = self._k32.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)
        if h in (None, ctypes.c_void_p(-1).value):
            raise OSError(ctypes.get_last_error(), f'CreateFile failed for {path}')
        self.h = ctypes.c_void_p(h)

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p),
                        ('Offset', wt.DWORD), ('OffsetHigh', wt.DWORD), ('hEvent', ctypes.c_void_p)]
        self._OV = OVERLAPPED

    @staticmethod
    def find() -> str | None:
        import ctypes
        import ctypes.wintypes as wt

        class GUID(ctypes.Structure):
            _fields_ = [('d1', wt.DWORD), ('d2', wt.WORD), ('d3', wt.WORD), ('d4', ctypes.c_ubyte * 8)]

        class IFDATA(ctypes.Structure):
            _fields_ = [('cbSize', wt.DWORD), ('guid', GUID), ('flags', wt.DWORD),
                        ('reserved', ctypes.c_void_p)]

        hid, setup = ctypes.WinDLL('hid'), ctypes.WinDLL('setupapi')
        setup.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        g = GUID()
        hid.HidD_GetHidGuid(ctypes.byref(g))
        hdi = ctypes.c_void_p(setup.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x12))
        want = f'vid_{VID:04x}&pid_{PID:04x}'
        try:
            i = 0
            while True:
                d = IFDATA()
                d.cbSize = ctypes.sizeof(d)
                if not setup.SetupDiEnumDeviceInterfaces(hdi, None, ctypes.byref(g), i, ctypes.byref(d)):
                    return None
                i += 1
                need = wt.DWORD()
                setup.SetupDiGetDeviceInterfaceDetailW(hdi, ctypes.byref(d), None, 0, ctypes.byref(need), None)
                buf = ctypes.create_string_buffer(need.value)
                ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
                if setup.SetupDiGetDeviceInterfaceDetailW(hdi, ctypes.byref(d), buf, need, None, None):
                    path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                    if want in path.lower():
                        return path
        finally:
            setup.SetupDiDestroyDeviceInfoList(hdi)

    def flush(self):
        self._hid.HidD_FlushQueue(self.h)

    def _io(self, fn, buf, n, timeout: float) -> int | None:
        c = self._c
        ov = self._OV()
        ov.hEvent = self._k32.CreateEventW(None, True, False, None)
        done = self._wt.DWORD()
        try:
            ok = fn(self.h, buf, n, None, c.byref(ov))
            if not ok:
                err = c.get_last_error()
                if err != 997:                                   # ERROR_IO_PENDING
                    raise OSError(err, 'HID I/O failed')
                if self._k32.WaitForSingleObject(c.c_void_p(ov.hEvent), int(timeout * 1000)) != 0:
                    self._k32.CancelIoEx(self.h, c.byref(ov))
                    self._k32.GetOverlappedResult(self.h, c.byref(ov), c.byref(done), True)
                    return None
            if not self._k32.GetOverlappedResult(self.h, c.byref(ov), c.byref(done), True):
                raise OSError(c.get_last_error(), 'HID I/O failed')
            return done.value
        finally:
            self._k32.CloseHandle(c.c_void_p(ov.hEvent))

    def write(self, frame: bytes):
        buf = self._c.create_string_buffer(b'\x00' + frame.ljust(REPORT_LEN, b'\x00'), REPORT_LEN + 1)
        if self._io(self._k32.WriteFile, buf, REPORT_LEN + 1, 1.0) is None:
            raise OSError(121, 'HID write timeout')

    def read(self, timeout: float) -> bytes | None:
        buf = self._c.create_string_buffer(REPORT_LEN + 1)
        n = self._io(self._k32.ReadFile, buf, REPORT_LEN + 1, timeout)
        return None if n is None else buf.raw[:n]

    def close(self):
        self._k32.CloseHandle(self.h)


def find_device() -> str | None:
    """Locate the DP100: /dev/ate-psu-dp100 or /dev/hidrawN on Linux, a HID
    interface path on Windows.  None if not attached."""
    return (_WindowsHid if sys.platform == 'win32' else _LinuxHidraw).find()


# ── Driver ────────────────────────────────────────────────────────────────────

class AlienDp100:
    """
    Driver for the ALIENTEK DP100.

        with AlienDp100() as ps:                 # auto-detect by VID:PID
            ps.configure(12.0, 1.0, output_on=True)
            print(ps.get_actual())

    Thread-safe: every frame exchange holds one lock.  After a transport error
    the handle is closed and is_connected turns False, so a supervising
    bridge can reconnect (same model as eez-psu-ps2k).
    """

    def __init__(self, port: str = 'auto'):
        """port : 'auto' (find by VID:PID), '/dev/ate-psu-dp100', '/dev/hidraw0',
                  or a Windows HID interface path."""
        self.port_name = port
        self._dev = None
        self._lock = threading.RLock()
        self._last_tx = 0.0
        self.info: dict = {}
        # CSV logging state
        self._log_thread: threading.Thread | None = None
        self._log_stop = threading.Event()
        self._log_fd = None
        self._log_writer = None

    # ── Connection ───────────────────────────────────────────────────────────

    def resolve_port(self) -> str | None:
        return find_device() if self.port_name == 'auto' else self.port_name

    def connect(self) -> 'AlienDp100':
        path = self.resolve_port()
        if not path:
            raise Dp100Error(f'DP100 (USB {VID:04X}:{PID:04X}) not found')
        self._dev = (_WindowsHid if sys.platform == 'win32' else _LinuxHidraw)(path)
        self.info = self.get_info()
        return self

    def disconnect(self):
        self.stop_logging()
        with self._lock:
            if self._dev:
                self._dev.close()
            self._dev = None

    def __enter__(self) -> 'AlienDp100':
        return self.connect()

    def __exit__(self, *_):
        self.disconnect()

    @property
    def is_connected(self) -> bool:
        return self._dev is not None

    # ── Frame layer ────────────────────────────────────────────────────────────

    def transfer(self, func: int, data: bytes = b'') -> bytes:
        """Send one frame, return the payload of the matching reply."""
        frame = build_frame(func, data)
        with self._lock:
            if not self._dev:
                raise Dp100Error('Not connected')
            last = 'no reply'
            for _ in range(_RETRIES):
                wait = _MIN_DELAY - (time.monotonic() - self._last_tx)
                if wait > 0:
                    time.sleep(wait)
                try:
                    self._dev.flush()
                    self._dev.write(frame)
                    self._last_tx = time.monotonic()
                    deadline = self._last_tx + _REPLY_TIMEOUT
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        rep = self._dev.read(left)
                        if not rep:
                            break
                        try:
                            f, payload = parse_frame(rep)
                        except Dp100Error as exc:
                            last = str(exc)
                            continue
                        if f == func:
                            return payload
                        # function 0x00 with data 00 is the device's NACK for
                        # a frame it could not parse (weigu issue #1 capture)
                        last = f'unexpected reply function 0x{f:02X} ({payload.hex(" ")})'
                except OSError as exc:
                    print(f'[Driver] HID I/O error: {exc} - closing for recovery', flush=True)
                    try:
                        self._dev.close()
                    except Exception:
                        pass
                    self._dev = None
                    raise Dp100Error(f'HID I/O error: {exc}')
            raise Dp100Error(f'0x{func:02X}: {last}')

    # ── Identification ───────────────────────────────────────────────────────

    def get_info(self) -> dict:
        p = self.transfer(FN_DEVICE_INFO)
        if len(p) < 40:
            raise Dp100Error(f'DEVICE_INFO too short ({len(p)} bytes)')
        name = p[0:16].split(b'\x00', 1)[0].decode('ascii', 'replace').strip()
        hw, app, boot, area = struct.unpack_from('<HHHH', p, 16)
        year, month, day = struct.unpack_from('<HBB', p, 36)
        return {
            'model':    name,
            'hw_ver':   f'{hw / 10:.1f}',
            'fw_ver':   f'{app / 10:.1f}',
            'boot_ver': f'{boot / 10:.1f}',
            'run_area': 'APP' if area == 0xAA else 'BOOT',
            # The vendor DLL shows the last 4 serial bytes as 8 hex digits
            'serial':   p[32:36].hex().upper(),
            'serial_full': p[24:36].hex().upper(),
            'date':     f'{year:04d}-{month:02d}-{day:02d}',
        }

    # ── Readback ───────────────────────────────────────────────────────────────

    def get_basic(self) -> dict:
        """0x30 live readings (no output-state flag — see get_actual)."""
        p = self.transfer(FN_BASIC_INFO)
        if len(p) < 16:
            raise Dp100Error(f'BASIC_INFO too short ({len(p)} bytes)')
        vin, vout, iout, vmax, t1, t2, v5 = struct.unpack_from('<7H', p, 0)
        mode, st = p[14], p[15]
        return {
            'vin':    vin / 1000, 'v': vout / 1000, 'i': iout / 1000,
            'vo_max': vmax / 1000,
            'temp1':  t1 / 10, 'temp2': t2 / 10, 'dc5v': v5 / 1000,
            'mode':   OUT_MODES.get(mode, f'?{mode}'),
            'fault':  WORK_STATE.get(st, f'?{st}'),
        }

    def get_setpoints(self) -> dict:
        """0x35/0x80 active (volatile) setpoint + output state + active preset."""
        return self._decode_set(self.transfer(FN_BASIC_SET, bytes([_SET_READ_ACTIVE])))

    def get_preset(self, n: int) -> dict:
        """0x35/0x0n stored preset n (0–9)."""
        if not 0 <= n <= 9:
            raise ValueError('preset must be 0-9')
        return self._decode_set(self.transfer(FN_BASIC_SET, bytes([n])))

    @staticmethod
    def _decode_set(p: bytes) -> dict:
        if len(p) < 10:
            raise Dp100Error(f'BASIC_SET reply too short ({len(p)} bytes)')
        idx, state = p[0], p[1]
        v, i, ovp, ocp = struct.unpack_from('<4H', p, 2)
        return {'preset': idx & 0x0F, 'on': bool(state),
                'v_set': v / 1000, 'i_set': i / 1000,
                'ovp': ovp / 1000, 'ocp': ocp / 1000}

    def get_actual(self) -> dict:
        """Live readings + output state in one dict (two frames).

        v, i, p, vin, vo_max, temp1, temp2, dc5v, mode ('CC'|'CV'|'OFF'|'NOIN'),
        fault ('OK'|'OVP'|'OCP'|'OPP'|'OTP'|'REP'|'UVP'), on, CC, CV
        """
        with self._lock:
            d = self.get_basic()
            s = self.get_setpoints()
        d['on'] = s['on']
        d['p'] = d['v'] * d['i']
        d['CC'] = d['mode'] == 'CC'
        d['CV'] = d['mode'] == 'CV'
        return d

    def get_system(self) -> dict:
        p = self.transfer(FN_SYSTEM_INFO)
        if len(p) < 6:
            raise Dp100Error(f'SYSTEM_INFO too short ({len(p)} bytes)')
        otp, opp = struct.unpack_from('<HH', p, 0)
        return {'otp': otp, 'opp': opp / 10, 'backlight': p[4], 'volume': p[5],
                # 6-byte reply = firmware < V1.3, which lacks these two
                'rev_protect': bool(p[6]) if len(p) >= 8 else None,
                'auto_output': bool(p[7]) if len(p) >= 8 else None}

    # ── Setpoints / output ────────────────────────────────────────────────────

    def _write_active(self, on: bool, v: float, i: float, preset: int = 0):
        """0x2n: output state + volatile V/I.  OVP/OCP bytes are sent as 0
        exactly as the vendor DLL does — the device ignores them here."""
        data = struct.pack('<BBHHHH', _SET_WRITE | (preset & 0x0F), int(bool(on)),
                           _mv(v, V_MAX), _mv(i, I_MAX), 0, 0)
        ack = self.transfer(FN_BASIC_SET, data)
        if ack[:1] != b'\x01':
            raise Dp100Error(f'Setpoint write rejected ({ack.hex(" ")})')

    def configure(self, volts: float | None = None, amps: float | None = None,
                  output_on: bool | None = None) -> dict:
        """Read-merge-write the active setpoint.  None leaves a field unchanged.
        Returns the setpoint read back after the write."""
        with self._lock:
            cur = self.get_setpoints()
            v = cur['v_set'] if volts is None else _check(volts, 0, V_MAX, 'voltage')
            i = cur['i_set'] if amps is None else _check(amps, 0, I_MAX, 'current')
            on = cur['on'] if output_on is None else output_on
            self._write_active(on, v, i, cur['preset'])
            time.sleep(_SETTLE)
            return self.get_setpoints()

    def set_voltage(self, volts: float):
        self.configure(volts=volts)

    def set_current(self, amps: float):
        self.configure(amps=amps)

    def set_output(self, on: bool):
        self.configure(output_on=on)

    # ── Presets (the only way to change OVP/OCP) ─────────────────────────────────

    def save_preset(self, n: int, volts: float, amps: float, ovp: float, ocp: float):
        """0x6n: store V/I/OVP/OCP in preset n (1–9; 0 is reserved)."""
        if n not in PRESETS:
            raise ValueError('preset must be 1-9 (0 is reserved for the PC link)')
        data = struct.pack('<BBHHHH', _SET_SAVE | n, 0,
                           _mv(_check(volts, 0, V_MAX, 'voltage'), V_MAX),
                           _mv(_check(amps, 0, I_MAX, 'current'), I_MAX),
                           _mv(_check(ovp, 0, OVP_MAX, 'OVP'), OVP_MAX),
                           _mv(_check(ocp, 0, OCP_MAX, 'OCP'), OCP_MAX))
        ack = self.transfer(FN_BASIC_SET, data)
        if ack[:1] != b'\x01':
            raise Dp100Error(f'Preset save rejected ({ack.hex(" ")})')

    def recall_preset(self, n: int):
        """0xAn: make preset n active.  Turns the output OFF first — the
        firmware is reported to switch the output ON by itself when leaving
        preset 0 (jjcarrier/vicon issue #17)."""
        if n not in PRESETS:
            raise ValueError('preset must be 1-9 (0 cannot be recalled until power-cycle)')
        with self._lock:
            cur = self.get_setpoints()
            if cur['on']:
                self._write_active(False, cur['v_set'], cur['i_set'], cur['preset'])
                time.sleep(_SETTLE)
            ack = self.transfer(FN_BASIC_SET, bytes([_SET_USE | n]) + bytes(9))
            if ack[:1] != b'\x01':
                raise Dp100Error(f'Preset recall rejected ({ack.hex(" ")})')
            time.sleep(_SETTLE)
            after = self.get_setpoints()
            if after['on']:
                self._write_active(False, after['v_set'], after['i_set'], after['preset'])

    def set_protection(self, ovp: float | None = None, ocp: float | None = None):
        """Change OVP and/or OCP of the ACTIVE preset.

        The DP100 only takes OVP/OCP through a stored preset, so: rewrite the
        preset with its OWN stored V/I and the new limits, re-select it so the
        limits take effect, then put the active (volatile) V/I and output
        state back.  Only OVP/OCP change; the output is briefly switched off
        during the re-select.  (Saving the active V/I instead would overwrite
        the preset's stored V with whatever the input currently caps it to —
        seen on hardware with no input: 2.000 V stored became 0.060 V.)"""
        with self._lock:
            cur = self.get_setpoints()
            n = cur['preset']
            if n not in PRESETS:
                raise Dp100Error('Active preset is 0, whose OVP/OCP cannot be written '
                                 'over USB - recall a preset 1-9 first')
            stored = self.get_preset(n)
            self.save_preset(n, stored['v_set'], stored['i_set'],
                             cur['ovp'] if ovp is None else ovp,
                             cur['ocp'] if ocp is None else ocp)
            self.recall_preset(n)
            self._write_active(cur['on'], cur['v_set'], cur['i_set'], n)
            time.sleep(_SETTLE)

    # ── System settings ───────────────────────────────────────────────────────────

    def set_system(self, otp: int | None = None, opp: float | None = None,
                   backlight: int | None = None, volume: int | None = None,
                   rev_protect: bool | None = None, auto_output: bool | None = None):
        """Read-merge-write the 0x40 system block (8 bytes, firmware ≥ V1.3)."""
        with self._lock:
            s = self.get_system()
            if s['rev_protect'] is None:
                raise Dp100Error('Firmware < V1.3 returns a 6-byte system block; writing '
                                 'it is not supported by this driver')
            otp = s['otp'] if otp is None else int(_check(otp, OTP_MIN, OTP_MAX, 'OTP'))
            opp = s['opp'] if opp is None else _check(opp, 0, OPP_MAX, 'OPP')
            bl = s['backlight'] if backlight is None else int(_check(backlight, 0, 4, 'backlight'))
            vol = s['volume'] if volume is None else int(_check(volume, 0, 4, 'volume'))
            rep = s['rev_protect'] if rev_protect is None else rev_protect
            auto = s['auto_output'] if auto_output is None else auto_output
            data = struct.pack('<HHBBBB', otp, int(round(opp * 10)), bl, vol, int(rep), int(auto))
            ack = self.transfer(FN_SYSTEM_INFO, data)
            if ack[:1] != b'\x01':
                raise Dp100Error(f'System settings write rejected ({ack.hex(" ")})')

    # ── CSV logging (same model as eez-psu-ps2k) ─────────────────────────────────

    def start_logging(self, filepath: str, interval: float = 0.5,
                      duration: float | None = None):
        if self._log_thread and self._log_thread.is_alive():
            raise RuntimeError('Logging already running - stop it first')
        interval = max(interval, 0.05)
        filepath = os.path.normpath(filepath)
        write_header = not os.path.exists(filepath)
        self._log_fd = open(filepath, 'a', newline='', encoding='utf-8')
        self._log_writer = csv.writer(self._log_fd)
        if write_header:
            self._log_writer.writerow(['timestamp', 'elapsed_s', 'vin', 'v', 'i', 'p',
                                       'on', 'mode', 'fault', 'temp1', 'temp2'])
            self._log_fd.flush()
        self._log_stop.clear()
        self._log_thread = threading.Thread(target=self._log_worker, args=(interval, duration),
                                            daemon=True, name='Dp100Logger')
        self._log_thread.start()
        print(f'[DP100 Logger] Started -> {filepath}  interval={interval:.2f}s'
              + (f'  duration={duration:g}s' if duration else '  (manual stop)'), flush=True)

    def stop_logging(self):
        """Stop the logger; the worker closes the file itself (also when a
        duration expires on its own)."""
        if self._log_thread and self._log_thread.is_alive():
            self._log_stop.set()
            self._log_thread.join(timeout=5.0)
        self._log_thread = None

    @property
    def logging(self) -> bool:
        return bool(self._log_thread and self._log_thread.is_alive())

    def _log_worker(self, interval: float, duration: float | None):
        t0 = time.monotonic()
        try:
            while not self._log_stop.is_set():
                elapsed = time.monotonic() - t0
                if duration is not None and elapsed >= duration:
                    break
                row = [datetime.now().isoformat(timespec='milliseconds'), f'{elapsed:.3f}']
                try:
                    d = self.get_actual()
                    row += [f'{d["vin"]:.3f}', f'{d["v"]:.3f}', f'{d["i"]:.3f}', f'{d["p"]:.3f}',
                            int(d['on']), d['mode'], d['fault'], f'{d["temp1"]:.1f}', f'{d["temp2"]:.1f}']
                except Exception as exc:
                    row += ['ERR'] * 8 + [str(exc)[:40]]
                self._log_writer.writerow(row)
                self._log_fd.flush()
                self._log_stop.wait(max(0.0, t0 + elapsed + interval - time.monotonic()))
        except Exception as exc:
            print(f'[DP100 Logger] Fatal error: {exc}', flush=True)
        finally:
            self._log_stop.set()
            try:
                self._log_fd.close()
            except Exception:
                pass
            self._log_fd = self._log_writer = None
            print('[DP100 Logger] Stopped', flush=True)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _check(value: float, lo: float, hi: float, what: str) -> float:
    if not lo <= value <= hi:
        raise ValueError(f'{what} {value:g} out of range {lo:g}..{hi:g}')
    return value


def _mv(value: float, hi: float) -> int:
    """V or A → mV or mA, clamped to the u16 field (range already checked)."""
    return max(0, min(int(round(hi * 1000 + 50)), int(round(value * 1000))))


if __name__ == '__main__':
    # Read-only smoke test:  python psu_dp100_driver.py [port]
    with AlienDp100(sys.argv[1] if len(sys.argv) > 1 else 'auto') as ps:
        print('info    :', ps.info)
        print('basic   :', ps.get_basic())
        print('setpoint:', ps.get_setpoints())
        print('system  :', ps.get_system())
