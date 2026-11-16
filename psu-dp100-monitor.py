#!/usr/bin/env python3
"""
psu-dp100-monitor.py  —  Health check for the ALIENTEK DP100 bridge stack

Tests the stack end to end and logs pass/fail per stage (syslog on Linux,
console everywhere).  Stops at the first failure.

  1. device   — /dev/ate-psu-dp100 exists (Linux only; skipped with --no-device)
  2. tcp      — TCP connect to the bridge
  3. idn      — *IDN? starts with ALIENTEK,DP100
  4. reading  — MEAS:VOLT?;CURR?;:SYST:MEAS? INP;:STAT:QUES:COND? returns numbers
                 (not 9.91E+37) and QUES bit 12 (DP100 not connected) is clear
  5. errors   — this check added nothing to the error queue.  The queue is
                 shared by all clients, so the monitor compares SYST:ERR:COUNt?
                 before and after instead of reading (and stealing) entries.

Only queries that always answer are used: a settings query such as OUTP?
correctly returns nothing while the DP100 is unplugged, which would shift
the reply fields.

Usage:
  python3 psu-dp100-monitor.py                       # bridge on this host, port 5026
  python3 psu-dp100-monitor.py --host 192.168.1.6    # remote bridge (skips stage 1)
  python3 psu-dp100-monitor.py --quiet               # syslog only (systemd timer)
Exit code 0 = all stages passed, 1 = a stage failed.
"""

import argparse
import os
import socket
import sys
import time

DEVICE = '/dev/ate-psu-dp100'
TAG = 'ate-psu-dp100-monitor'
QUES_LINK = 0x1000

try:
    import syslog
except ImportError:              # Windows
    syslog = None

_quiet = False


def _log(ok: bool, msg: str):
    if syslog:
        syslog.syslog(syslog.LOG_NOTICE if ok else syslog.LOG_ERR, msg)
    if not _quiet:
        print(f'[{TAG}] {"OK   " if ok else "ERROR"} {msg}', flush=True)


def _query(sock: socket.socket, cmd: str, timeout: float) -> str:
    sock.sendall(cmd.encode('ascii') + b'\n')
    buf, deadline = b'', time.monotonic() + timeout
    while b'\n' not in buf:
        if time.monotonic() > deadline:
            raise TimeoutError(f'no reply to {cmd!r} within {timeout:.0f}s')
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError('bridge closed the connection')
        buf += chunk
    return buf.split(b'\n', 1)[0].decode('ascii', 'replace').strip()


def run_check(host: str, port: int, timeout: float, check_device: bool) -> bool:
    if syslog:
        syslog.openlog(TAG, syslog.LOG_PID, syslog.LOG_DAEMON)
    if check_device:
        if not os.path.exists(DEVICE):
            _log(False, f'FAIL stage=device reason={DEVICE} missing (unplugged, USB-A not in USBD mode, or udev rule not installed)')
            return False
        _log(True, f'PASS stage=device {DEVICE} -> {os.path.realpath(DEVICE)}')
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        _log(False, f'FAIL stage=tcp reason=cannot connect to {host}:{port}: {exc}')
        return False
    try:
        _log(True, f'PASS stage=tcp {host}:{port}')
        stage = 'idn'
        idn = _query(sock, '*IDN?', timeout)
        if not idn.startswith('ALIENTEK,DP100'):
            _log(False, f'FAIL stage=idn reason=unexpected {idn!r}')
            return False
        _log(True, f'PASS stage=idn {idn}')
        stage = 'reading'
        before = int(_query(sock, 'SYST:ERR:COUN?', timeout))
        r = _query(sock, 'MEAS:VOLT?;CURR?;:SYST:MEAS? INP;:STAT:QUES:COND?;:STAT:OPER:COND?',
                   timeout).split(';')
        v, i, vin, ques, oper = float(r[0]), float(r[1]), float(r[2]), int(r[3]), int(r[4])
        if ques & QUES_LINK or max(v, i, vin) > 9e37:
            _log(False, f'FAIL stage=reading reason=DP100 not connected to the bridge ({";".join(r)})')
            return False
        state = 'ON CV' if oper & 0x100 else 'ON CC' if oper & 0x400 else 'OFF'
        _log(True, f'PASS stage=reading {v:.3f} V  {i:.3f} A  output {state}  Vin {vin:.2f} V  QUES {ques}')
        stage = 'errors'
        after = int(_query(sock, 'SYST:ERR:COUN?', timeout))
        if after > before:
            _log(False, f'FAIL stage=errors reason=check queued {after - before} error(s)')
            return False
        _log(True, f'PASS stage=errors none added ({after} queued by other clients)' if after
             else 'PASS stage=errors none added')
    except (OSError, TimeoutError, ConnectionError, ValueError, IndexError) as exc:
        _log(False, f'FAIL stage={stage} reason={exc}')
        return False
    finally:
        sock.close()
    _log(True, 'Health check PASSED')
    return True


def main():
    global _quiet
    p = argparse.ArgumentParser(description='ALIENTEK DP100 bridge health check',
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=5026)
    p.add_argument('--timeout', type=float, default=5.0)
    p.add_argument('--no-device', action='store_true', help='skip the /dev/ate-psu-dp100 check')
    p.add_argument('--quiet', '-q', action='store_true', help='syslog only')
    a = p.parse_args()
    _quiet = a.quiet
    check_device = (not a.no_device and sys.platform.startswith('linux')
                    and a.host in ('127.0.0.1', 'localhost'))
    sys.exit(0 if run_check(a.host, a.port, a.timeout, check_device) else 1)


if __name__ == '__main__':
    main()
