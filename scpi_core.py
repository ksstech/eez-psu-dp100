"""
scpi_core.py  —  Minimal SCPI-1999 parser/dispatcher + IEEE 488.2 status model

Shared, verbatim, by every bridge in this family (eez-alien-dp100,
eez-alien-el15).  There is no package both repos could import from without
one depending on the other, so each carries its own copy — edit it in one
repo, copy it to the other unchanged (compare with: git diff --no-index).

What it implements
──────────────────
  * Header matching against patterns written the way programming manuals
    write them:  "[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]"
    — upper-case letters are the short form, the whole word the long form,
    [...] is optional, a trailing "?" marks the query form.  Case-insensitive.
  * Program messages with several units separated by ';'.  A unit whose
    header has no leading ':' is first tried relative to the previous unit's
    path (SCPI-1999 vol.1 §6.2.4), then from the root, so both
    "SOUR:VOLT 5;CURR 1" and "VOLT 5;CURR 1" work.  Common commands (*XXX)
    do not change the path.
  * Parameters: NRf numbers with optional unit suffix and SI prefix
    (5, 5.0, 5E0, 500mV, 1.5A), MINimum|MAXimum|DEFault, booleans ON|OFF|1|0,
    character data matched long/short, quoted strings.
  * Error/event queue (SYSTem:ERRor[:NEXT]?, :COUNt?, :ALL?), 20 deep, with
    -350 "Queue overflow" as SCPI requires.  Errors never produce a reply
    line of their own — a failing query simply returns nothing, exactly like
    a real instrument; the error is read from the queue.
  * IEEE 488.2 common commands: *IDN? *RST *CLS *ESE *ESE? *ESR? *SRE *SRE?
    *STB? *OPC *OPC? *WAI *TST?
  * STATus:QUEStionable and STATus:OPERation (CONDition / EVENt / ENABle /
    PTRansition / NTRansition) and STATus:PRESet.  Condition bits come from a
    device callback; transitions are latched into the event register each
    time the condition is sampled (every status query, and every time the
    bridge's watchdog polls the device).

Deliberately not implemented: numeric suffixes on headers (OUTPut2 — these
instruments have one channel), block data, expressions, *SAV/*RCL here
(the device module registers those itself when the hardware has presets).
"""

import math
import re

# ── Standard SCPI error codes (SCPI-1999 vol.2 §21.8) ───────────────────────
ERRORS = {
    0:    'No error',
    -100: 'Command error',
    -101: 'Invalid character',
    -102: 'Syntax error',
    -104: 'Data type error',
    -108: 'Parameter not allowed',
    -109: 'Missing parameter',
    -113: 'Undefined header',
    -121: 'Invalid character in number',
    -131: 'Invalid suffix',
    -141: 'Invalid character data',
    -150: 'String data error',
    -200: 'Execution error',
    -203: 'Command protected',
    -221: 'Settings conflict',
    -222: 'Data out of range',
    -224: 'Illegal parameter value',
    -240: 'Hardware error',
    -241: 'Hardware missing',
    -300: 'Device-specific error',
    -310: 'System error',
    -330: 'Self-test failed',
    -350: 'Queue overflow',
    -363: 'Input buffer overrun',
    -410: 'Query INTERRUPTED',
    -420: 'Query UNTERMINATED',
}

# IEEE 488.2 Standard Event Status Register bits
ESR_OPC, ESR_QYE, ESR_DDE, ESR_EXE, ESR_CME, ESR_PON = 0x01, 0x04, 0x08, 0x10, 0x20, 0x80
# Status Byte bits
STB_EAV, STB_QUES, STB_MAV, STB_ESB, STB_MSS, STB_OPER = 0x04, 0x08, 0x10, 0x20, 0x40, 0x80

_QUEUE_DEPTH = 20


class ScpiError(Exception):
    """Raise from a handler to queue a standard SCPI error.

    code   : negative SCPI error number (e.g. -222), or a positive
             device-specific number
    detail : optional text appended to the standard message after ';'
             (SCPI-1999 vol.2 §21.8.2 allows device-dependent info there)
    """

    def __init__(self, code: int, detail: str = ''):
        self.code = code
        base = ERRORS.get(code, ERRORS.get(code // 10 * 10, 'Device-specific error'))
        self.text = f'{base};{detail}' if detail else base
        super().__init__(f'{code},"{self.text}"')


# ── Header patterns ──────────────────────────────────────────────────────────

class _Node:
    __slots__ = ('short', 'long', 'optional')

    def __init__(self, word: str, optional: bool):
        self.long = word.upper()
        m = re.match(r'[A-Z0-9]*', word)
        self.short = (m.group(0) if m and m.group(0) else word).upper()
        self.optional = optional

    def matches(self, tok: str) -> bool:
        return tok == self.short or tok == self.long


def _compile(pattern: str) -> tuple:
    """'[SOURce:]VOLTage[:LEVel]?' -> ([nodes], is_query)."""
    is_query = pattern.endswith('?')
    if is_query:
        pattern = pattern[:-1]
    nodes, depth, word = [], 0, ''
    for ch in pattern + ':':
        if ch == '[':
            if word:
                nodes.append(_Node(word, depth > 0))
                word = ''
            depth += 1
        elif ch == ']':
            if word:
                nodes.append(_Node(word, True))
                word = ''
            depth -= 1
        elif ch == ':':
            if word:
                nodes.append(_Node(word, depth > 0))
                word = ''
        else:
            word += ch
    return nodes, is_query


def _match(nodes: list, toks: list) -> bool:
    if not toks:
        return all(n.optional for n in nodes)
    if not nodes:
        return False
    n = nodes[0]
    if n.matches(toks[0]) and _match(nodes[1:], toks[1:]):
        return True
    return n.optional and _match(nodes[1:], toks)


# ── Parameter helpers (handlers call these) ─────────────────────────────────

_SI = {'': 1.0, 'K': 1e3, 'M': 1e-3, 'U': 1e-6, 'N': 1e-9, 'MA': 1e6}
_NUM_RE = re.compile(r'^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]*)$')


def num(param: str, lo: float, hi: float, default: float | None = None,
        unit: str = '') -> float:
    """Parse an NRf parameter with MIN/MAX/DEF and optional unit suffix.

    Out-of-range values raise -222 rather than being clamped — silently
    clamping a setpoint is exactly the kind of leniency that makes a test
    rig lie.  unit is the base unit letter(s) accepted as a suffix
    ('V', 'A', 'W', 'OHM', 'S').
    """
    p = param.strip()
    up = p.upper()
    if up in ('MIN', 'MINIMUM'):
        return lo
    if up in ('MAX', 'MAXIMUM'):
        return hi
    if up in ('DEF', 'DEFAULT'):
        if default is None:
            raise ScpiError(-224, 'DEFault not defined here')
        return default
    m = _NUM_RE.match(p)
    if not m:
        raise ScpiError(-104 if p and p[0].isalpha() else -121, p)
    value = float(m.group(1))
    suffix = m.group(2).upper()
    if suffix:
        base = unit.upper()
        if base and suffix.endswith(base):
            prefix = suffix[:-len(base)]
        elif not base:
            prefix = suffix
        else:
            raise ScpiError(-131, m.group(2))
        # IEEE 488.2 §7.7.3.3: 'M' is milli and 'MA' mega — except MOHM and
        # MHZ, which are mega by long-standing convention.
        if prefix not in _SI:
            raise ScpiError(-131, m.group(2))
        value *= 1e6 if (prefix == 'M' and base in ('OHM', 'HZ')) else _SI[prefix]
    if not math.isfinite(value):
        raise ScpiError(-222, p)
    # Tolerance for decimal round-off, e.g. 30.0000001 against a 30 V max
    eps = 1e-9 * max(1.0, abs(hi))
    if value < lo - eps or value > hi + eps:
        raise ScpiError(-222, f'{value:g} not in {lo:g}..{hi:g}')
    return min(max(value, lo), hi)


def boolean(param: str) -> bool:
    up = param.strip().upper()
    if up in ('ON', '1'):
        return True
    if up in ('OFF', '0'):
        return False
    try:
        return round(float(up)) != 0   # IEEE 488.2: any NRf, rounded
    except ValueError:
        raise ScpiError(-224, param.strip())


def choice(param: str, options: dict):
    """Match character data against {'CURRent': value, 'VOLTage': value}."""
    tok = param.strip().upper()
    for word, value in options.items():
        n = _Node(word, False)
        if n.matches(tok):
            return value
    raise ScpiError(-224, param.strip())


def string(param: str) -> str:
    p = param.strip()
    if len(p) >= 2 and p[0] == p[-1] and p[0] in '"\'':
        return p[1:-1].replace(p[0] * 2, p[0])
    raise ScpiError(-150, 'quoted string expected')


def nparams(params: list, n_min: int, n_max: int | None = None):
    n_max = n_min if n_max is None else n_max
    if len(params) < n_min:
        raise ScpiError(-109)
    if len(params) > n_max:
        raise ScpiError(-108)


def nr1(b: bool | int) -> str:
    return str(int(b))


# ── Engine ───────────────────────────────────────────────────────────────────

class ScpiEngine:
    """
    Register commands with add(), then feed each received line to execute().

        eng = ScpiEngine(idn=lambda: 'ACME,X1,123,1.0', reset=do_rst)
        eng.add('[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]',
                set=lambda p: ..., query=lambda p: '12.000')
        reply = eng.execute('VOLT 12;VOLT?')     # -> '12.000'  ('' = no reply)

    Handlers take the parameter list (strings, already split on ',') and
    return a string (queries) or None (commands).  Raise ScpiError for a
    standard error; any other exception is queued as -300 with its message.
    """

    def __init__(self, idn, reset=None, self_test=None,
                 ques_condition=None, oper_condition=None):
        self._idn = idn
        self._reset = reset
        self._self_test = self_test
        self._cmds: list = []            # (nodes, set_fn, query_fn)
        self._common: dict = {}          # device-specific '*XXX' handlers
        self.errors: list = []
        self.esr = ESR_PON               # power-on bit set at start, per 488.2
        self.ese = 0
        self.sre = 0
        self._regs = {}
        for name, cb in (('QUES', ques_condition), ('OPER', oper_condition)):
            self._regs[name] = {'cb': cb, 'cond': 0, 'event': 0, 'enable': 0,
                                'ptr': 0x7FFF, 'ntr': 0}
        self._register_builtins()

    # -- registration --------------------------------------------------------

    def add(self, pattern: str, set=None, query=None):
        """Register a command.  Pass set= and/or query= handlers; the pattern
        is written without '?' — the query form is matched automatically."""
        nodes, _ = _compile(pattern)
        self._cmds.append((nodes, set, query))

    def add_common(self, header: str, fn):
        """Register a device-specific common command such as '*SAV', '*RCL'
        or '*OPT?'.  fn(params) returns a string for queries, else None."""
        self._common[header.upper()] = fn

    # -- errors / status ---------------------------------------------------------

    def push_error(self, code: int, text: str):
        if len(self.errors) >= _QUEUE_DEPTH:
            self.errors[-1] = (-350, ERRORS[-350])
            return
        self.errors.append((code, text))
        if -199 <= code <= -100:
            self.esr |= ESR_CME
        elif -299 <= code <= -200:
            self.esr |= ESR_EXE
        elif -399 <= code <= -300 or code > 0:
            self.esr |= ESR_DDE
        elif -499 <= code <= -400:
            self.esr |= ESR_QYE

    def sample_status(self):
        """Read condition callbacks and latch transitions into event registers.
        Safe to call often; the bridge watchdog calls it on every poll."""
        for reg in self._regs.values():
            if not reg['cb']:
                continue
            try:
                new = int(reg['cb']()) & 0x7FFF
            except Exception:
                continue
            old = reg['cond']
            rising, falling = new & ~old, old & ~new
            reg['event'] |= (rising & reg['ptr']) | (falling & reg['ntr'])
            reg['cond'] = new

    def stb(self) -> int:
        self.sample_status()
        s = 0
        if self.errors:
            s |= STB_EAV
        if self._regs['QUES']['event'] & self._regs['QUES']['enable']:
            s |= STB_QUES
        if self.esr & self.ese:
            s |= STB_ESB
        if self._regs['OPER']['event'] & self._regs['OPER']['enable']:
            s |= STB_OPER
        if s & self.sre & ~STB_MSS:
            s |= STB_MSS
        return s

    # -- execution ------------------------------------------------------------

    def execute(self, message: str) -> str:
        replies = []
        path: list = []
        for unit in _split(message, ';'):
            unit = unit.strip()
            if not unit:
                continue
            try:
                header, params = _split_header(unit)
                if header.startswith('*'):
                    r = self._run_common(header.upper(), params)
                else:
                    r, path = self._run(header, params, path)
                if r is not None:
                    replies.append(r)
            except ScpiError as e:
                self.push_error(e.code, e.text)
            except (ValueError, IndexError) as e:
                self.push_error(-224, ERRORS[-224] + f';{e}')
            except Exception as e:                    # device / driver fault
                self.push_error(-300, f'{ERRORS[-300]};{type(e).__name__}: {e}'
                                .replace('"', "'"))
        return ';'.join(replies)

    def _run(self, header: str, params: list, path: list):
        is_query = header.endswith('?')
        h = header[:-1] if is_query else header
        absolute = h.startswith(':')
        toks = [t.upper() for t in h.lstrip(':').split(':')]
        if not all(toks):
            raise ScpiError(-102, header)
        candidates = [toks] if absolute or not path else [path + toks, toks]
        for cand in candidates:
            for nodes, set_fn, query_fn in self._cmds:
                if not _match(nodes, cand):
                    continue
                fn = query_fn if is_query else set_fn
                if fn is None:
                    # header exists but not in this form (query-only / set-only)
                    raise ScpiError(-113, header)
                result = fn(params)
                new_path = cand[:-1]
                return (result if is_query else None), new_path
        raise ScpiError(-113, header)

    def _run_common(self, header: str, params: list):
        if header in self._common:
            return self._common[header](params)
        if header == '*IDN?':
            return self._idn()
        if header == '*RST':
            if self._reset:
                self._reset()
            return None
        if header == '*CLS':
            self.errors.clear()
            self.esr = 0
            for reg in self._regs.values():
                reg['event'] = 0
            return None
        if header == '*ESR?':
            v, self.esr = self.esr, 0
            return str(v)
        if header == '*ESE':
            nparams(params, 1)
            self.ese = int(num(params[0], 0, 255))
            return None
        if header == '*ESE?':
            return str(self.ese)
        if header == '*SRE':
            nparams(params, 1)
            self.sre = int(num(params[0], 0, 255)) & ~STB_MSS
            return None
        if header == '*SRE?':
            return str(self.sre)
        if header == '*STB?':
            return str(self.stb())
        if header == '*OPC':
            # Every command here completes before the next is parsed.
            self.esr |= ESR_OPC
            return None
        if header == '*OPC?':
            return '1'
        if header == '*WAI':
            return None
        if header == '*TST?':
            return '0' if not self._self_test else str(int(self._self_test()))
        raise ScpiError(-113, header)

    # -- built-in SYSTem / STATus subsystems -----------------------------------

    def _register_builtins(self):
        def err_next(p):
            nparams(p, 0)
            if not self.errors:
                return '+0,"No error"'
            code, text = self.errors.pop(0)
            return f'{code:+d},"{text}"'

        def err_all(p):
            nparams(p, 0)
            if not self.errors:
                return '+0,"No error"'
            out = ','.join(f'{c:+d},"{t}"' for c, t in self.errors)
            self.errors.clear()
            return out

        self.add('SYSTem:ERRor[:NEXT]', query=err_next)
        self.add('SYSTem:ERRor:ALL', query=err_all)
        self.add('SYSTem:ERRor:COUNt', query=lambda p: str(len(self.errors)))
        self.add('SYSTem:VERSion', query=lambda p: '1999.0')

        for name, word in (('QUES', 'QUEStionable'), ('OPER', 'OPERation')):
            reg = self._regs[name]

            def cond(p, reg=reg):
                self.sample_status()
                return str(reg['cond'])

            def event(p, reg=reg):
                self.sample_status()
                v, reg['event'] = reg['event'], 0
                return str(v)

            def setter(key, reg=reg):
                def f(p):
                    nparams(p, 1)
                    reg[key] = int(num(p[0], 0, 32767))
                return f

            def getter(key, reg=reg):
                return lambda p: str(reg[key])

            self.add(f'STATus:{word}:CONDition', query=cond)
            self.add(f'STATus:{word}[:EVENt]', query=event)
            for key, node in (('enable', 'ENABle'), ('ptr', 'PTRansition'),
                              ('ntr', 'NTRansition')):
                self.add(f'STATus:{word}:{node}', set=setter(key), query=getter(key))

        def preset(p):
            for reg in self._regs.values():
                reg.update(enable=0, ptr=0x7FFF, ntr=0)

        self.add('STATus:PRESet', set=preset)


# ── Raw-socket SCPI server ─────────────────────────────────────────────────────
#
# The standard LAN-instrument transport: newline-terminated SCPI over TCP
# (port 5025 by convention).  Every reliability lesson from eez-ea-ps2k is
# here (eez/docs/bridge-reliability-patterns.md): TCP_NODELAY (pattern 6),
# 100 ms dispatch-on-timeout for clients that omit the newline (pattern 7),
# one lock shared with the bridge's watchdog (pattern 5).

MAX_LINE = 4096     # bytes; a longer unterminated message -> -363


def serve_tcp(bridge, host: str, port: int, tag: str = '[Bridge]'):
    """Accept clients forever.  bridge must provide .lock, .dispatch(line) -> str,
    .eng (ScpiEngine) and .disconnect().  Returns on Ctrl-C."""
    import signal
    import socket
    import threading

    # systemd stops services with SIGTERM, which by default ends Python without
    # running the finally-block below -- a BLE link was then left open with no
    # owner (seen with the EL15).  Treat SIGTERM like Ctrl-C so the bridge's
    # disconnect() always runs.
    def _sigterm(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except (ValueError, AttributeError):     # not the main thread / no SIGTERM
        pass

    def handle(conn, addr):
        print(f'{tag} Client connected: {addr[0]}:{addr[1]}', flush=True)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.settimeout(0.1)
        buf = b''

        def run(line: bytes) -> bool:
            text = line.decode('ascii', errors='replace').strip()
            if not text:
                return True
            with bridge.lock:
                resp = bridge.dispatch(text)
            if resp:
                try:
                    conn.sendall((resp + '\n').encode('ascii', errors='replace'))
                except OSError:
                    return False
            return True

        try:
            while True:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    if buf.strip():
                        line, buf = buf, b''
                        if not run(line):
                            break
                    continue
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_LINE and b'\n' not in buf:
                    buf = b''
                    with bridge.lock:
                        bridge.eng.push_error(-363, ERRORS[-363])
                    continue
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    if not run(line):
                        return
        except Exception as exc:
            print(f'{tag} Client {addr} error: {exc}', flush=True)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            print(f'{tag} Client disconnected: {addr[0]}:{addr[1]}', flush=True)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(5)
    srv.settimeout(1.0)
    print(f'{tag} Listening on {host}:{port}', flush=True)
    if host == '0.0.0.0':
        print(f'{tag} Accessible from LAN - ensure firewall allows port {port}', flush=True)
    try:
        while True:
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            threading.Thread(target=handle, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        print(f'\n{tag} Stop requested (Ctrl-C or SIGTERM), shutting down...', flush=True)
    finally:
        srv.close()
        bridge.disconnect()
        print(f'{tag} Stopped.', flush=True)


# ── Lexing helpers ───────────────────────────────────────────────────────────

def _split(s: str, sep: str) -> list:
    """Split on sep, but not inside quoted strings."""
    out, cur, quote = [], '', None
    for ch in s:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
            cur += ch
        elif ch == sep:
            out.append(cur)
            cur = ''
        else:
            cur += ch
    if quote:
        raise ScpiError(-150, 'unterminated string')
    out.append(cur)
    return out


def _split_header(unit: str) -> tuple:
    m = re.match(r'^(\S+)(?:\s+(.*))?$', unit, re.S)
    if not m:
        raise ScpiError(-102, unit)
    header, rest = m.group(1), (m.group(2) or '').strip()
    if not re.match(r'^:?\*?[A-Za-z][A-Za-z0-9_]*(?::[A-Za-z][A-Za-z0-9_]*)*\??$', header):
        raise ScpiError(-102, header)
    params = [p.strip() for p in _split(rest, ',')] if rest else []
    if any(p == '' for p in params):
        raise ScpiError(-102, 'empty parameter')
    return header, params
