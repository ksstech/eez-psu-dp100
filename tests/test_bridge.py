"""Offline tests for alien_dp100_bridge.py against a simulated DP100.

Covers the paths hardware on a bench cannot easily exercise on demand:
device unplugged, faults latching into STATus:QUEStionable, readback
mismatches.  stdlib only:  python -m unittest discover -s tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import alien_dp100_bridge as br
from alien_dp100_driver import Dp100Error


class FakeDp100:
    """Behaves like the real unit as observed on hardware: Vset capped at
    vo_max, output ON refused under UVP."""

    def __init__(self):
        self.connected = True
        self.vin = 20.0
        self.set = {'preset': 0, 'on': False, 'v_set': 5.0, 'i_set': 1.0, 'ovp': 30.5, 'ocp': 5.05}
        self.presets = {n: dict(self.set, preset=n) for n in range(10)}
        self.fault = 'OK'
        self.sys = {'otp': 80, 'opp': 105.0, 'backlight': 2, 'volume': 2,
                    'rev_protect': True, 'auto_output': False}
        self.info = {'model': 'ATK-DP100', 'serial': 'ABCD1234', 'fw_ver': '1.5', 'hw_ver': '1.4'}
        self.logging = False

    @property
    def is_connected(self):
        return self.connected

    def connect(self):
        if not self.connected:
            raise Dp100Error('not found')
        return self

    def _chk(self):
        if not self.connected:
            raise Dp100Error('HID I/O error')

    def get_info(self):
        self._chk()
        return self.info

    def vo_max(self):
        return min(30.0, max(0.06, self.vin - 0.5))

    def get_actual(self):
        self._chk()
        uvp = self.vin < 4.8
        on = self.set['on'] and self.fault == 'OK'
        v = self.set['v_set'] if on else 0.0
        i = 0.1 if on else 0.0
        return {'vin': self.vin, 'v': v, 'i': i, 'p': v * i, 'vo_max': self.vo_max(),
                'temp1': 30.0, 'temp2': 31.0, 'dc5v': 5.05,
                'mode': 'NOIN' if uvp else ('CV' if on else 'OFF'),
                'fault': 'UVP' if uvp else self.fault, 'on': self.set['on']}

    def get_setpoints(self):
        self._chk()
        return dict(self.set)

    def configure(self, v=None, i=None, on=None):
        self._chk()
        if v is not None:
            self.set['v_set'] = min(v, self.vo_max())
        if i is not None:
            self.set['i_set'] = i
        if on is not None:
            self.set['on'] = on and self.vin >= 4.8
        return dict(self.set)

    def get_system(self):
        self._chk()
        return dict(self.sys)

    def set_system(self, **kw):
        self._chk()
        self.sys.update({k: v for k, v in kw.items() if v is not None})

    def save_preset(self, n, v, i, ovp, ocp):
        self.presets[n] = {'preset': n, 'on': False, 'v_set': v, 'i_set': i, 'ovp': ovp, 'ocp': ocp}

    def recall_preset(self, n):
        self.set = dict(self.presets[n])

    def set_protection(self, ovp=None, ocp=None):
        if self.set['preset'] == 0:
            raise Dp100Error('Active preset is 0 — recall a preset 1–9 first')
        if ovp is not None:
            self.set['ovp'] = ovp
        if ocp is not None:
            self.set['ocp'] = ocp

    def stop_logging(self):
        pass

    def disconnect(self):
        pass


class Bridge(unittest.TestCase):
    def setUp(self):
        self.b = br.Dp100Bridge('auto')
        self.fake = FakeDp100()
        self.b.ps = self.fake
        self.b._on_connected = lambda: None
        self.b._idn = 'ALIENTEK,DP100,ABCD1234,1.5'

    def q(self, cmd):
        return self.b.dispatch(cmd)

    def err(self):
        return self.q('SYST:ERR?')

    def test_idn_and_measure(self):
        self.assertEqual(self.q('*IDN?'), 'ALIENTEK,DP100,ABCD1234,1.5')
        self.q('VOLT 12;CURR 0.5;OUTP ON')
        self.assertEqual(self.err(), '+0,"No error"')
        self.assertEqual(self.q('MEAS:VOLT?;CURR?;:OUTP?'), '+1.20000000E+01;+1.00000000E-01;1')
        self.assertEqual(self.q('STAT:OPER:COND?'), str(br.OPER_CV))

    def test_voltage_capped_by_input_is_reported(self):
        self.fake.vin = 9.0
        self.q('VOLT 12')
        self.assertTrue(self.err().startswith('-221,"Settings conflict;voltage limited to 8.500'))

    def test_uvp_refuses_output(self):
        self.fake.vin = 0.1
        self.q('OUTP ON')
        self.assertTrue(self.err().startswith('-221,'))
        self.assertEqual(self.q('STAT:QUES:COND?'), str(br.QUES_UVP))

    def test_unplugged_measure_returns_nan_and_queues_error(self):
        self.fake.connected = False
        self.b._last_reconnect_attempt = 1e18            # suppress reconnect
        self.assertEqual(self.q('MEAS:VOLT?'), br.NAN)
        self.assertTrue(self.err().startswith('-241,"Hardware missing'))
        self.assertEqual(self.q('VOLT?'), '')             # settings queries: no reply
        self.assertTrue(self.err().startswith('-241,'))
        self.assertEqual(self.q('*IDN?'), 'ALIENTEK,DP100,ABCD1234,1.5')
        self.assertEqual(self.q('STAT:QUES:COND?'), str(br.QUES_LINK))

    def test_fetch_before_any_reading(self):
        self.assertEqual(self.q('FETC?'), br.NAN)
        self.assertTrue(self.err().startswith('-230,'))
        self.q('MEAS?')
        self.assertEqual(self.q('FETC?'), '+0.00000000E+00')

    def test_fault_latches(self):
        self.q('STAT:QUES:ENAB 3;*SRE 8')
        self.q('OUTP ON')
        self.fake.fault = 'OCP'
        self.assertEqual(self.q('CURR:PROT:TRIP?'), '1')
        self.assertEqual(int(self.q('*STB?')) & 0x48, 0x48)     # QUES summary + MSS
        self.fake.fault = 'OK'
        self.assertEqual(self.q('STAT:QUES:COND?'), '0')
        self.assertEqual(self.q('STAT:QUES?'), str(br.QUES_OC))  # still latched
        self.assertEqual(self.q('STAT:QUES?'), '0')

    def test_protection_needs_preset(self):
        self.q('VOLT:PROT 20')
        self.assertTrue(self.err().startswith('-221,'))
        self.q('*RCL 3')
        self.q('VOLT:PROT 20;:CURR:PROT 2')
        self.assertEqual(self.err(), '+0,"No error"')
        self.assertEqual(self.q('VOLT:PROT?;:CURR:PROT?'), '+2.00000000E+01;+2.00000000E+00')

    def test_sav_rcl(self):
        self.q('APPL 7,0.7;*SAV 4;APPL 1,1;*RCL 4')
        self.assertEqual(self.q('APPL?'), '+7.00000000E+00,+7.00000000E-01')
        self.q('*SAV 0')
        self.assertTrue(self.err().startswith('-222,'))

    def test_rst(self):
        self.q('VOLT 12;OUTP ON;*RST')
        self.assertEqual(self.q('VOLT?;CURR?;OUTP?'), '+0.00000000E+00;+5.00000000E+00;0')

    def test_system_settings(self):
        self.q('POW:PROT 60;:SYST:TEMP:PROT 70;:SYST:BEEP:VOL 0;:OUTP:PON:STAT ON')
        self.assertEqual(self.err(), '+0,"No error"')
        self.assertEqual(self.fake.sys['opp'], 60)
        self.assertEqual(self.fake.sys['otp'], 70)
        self.assertEqual(self.fake.sys['volume'], 0)
        self.assertTrue(self.fake.sys['auto_output'])
        self.q('SYST:TEMP:PROT 90')
        self.assertTrue(self.err().startswith('-222,'))

    def test_input_voltage_selectors(self):
        self.assertEqual(self.q('SYST:MEAS?'), '+2.00000000E+01')
        self.assertEqual(self.q('SYST:MEAS? VOM;:SYST:MEAS? USB'), '+1.95000000E+01;+5.05000000E+00')
        self.assertEqual(self.q('SYST:MEAS:TEMP? 2'), '+3.10000000E+01')

    def test_sdl_lists_every_pattern(self):
        self.assertTrue(any(p.startswith('[SOURce:]VOLTage[:LEVel]') for p, _, _ in self.b.commands))
        self.assertTrue(all(isinstance(p, str) for p, _, _ in self.b.commands))


if __name__ == '__main__':
    unittest.main()
