"""Unit tests for scpi_core.py — stdlib only:  python -m unittest discover -s tests"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from scpi_core import ScpiEngine, ScpiError, num, boolean, choice, string


class Engine(unittest.TestCase):
    def setUp(self):
        self.v = 0.0
        self.on = False
        self.ques = 0
        self.eng = ScpiEngine(idn=lambda: 'ACME,X1,SN1,1.0',
                              reset=self._rst, ques_condition=lambda: self.ques)
        self.eng.add('[SOURce:]VOLTage[:LEVel][:IMMediate][:AMPLitude]',
                     set=lambda p: setattr(self, 'v', num(p[0], 0, 30, 0, 'V')),
                     query=lambda p: f'{self.v:.3f}')
        self.eng.add('[SOURce:]CURRent[:LEVel][:IMMediate][:AMPLitude]',
                     set=lambda p: None, query=lambda p: '1.000')
        self.eng.add('OUTPut[:STATe]',
                     set=lambda p: setattr(self, 'on', boolean(p[0])),
                     query=lambda p: str(int(self.on)))
        self.eng.add('MEASure[:SCALar]:VOLTage[:DC]', query=lambda p: '4.999')
        self.eng.add('MEASure[:SCALar]:CURRent[:DC]', query=lambda p: '0.100')

    def _rst(self):
        self.v, self.on = 0.0, False

    def err(self):
        return self.eng.execute('SYST:ERR?')

    def test_short_long_optional(self):
        for cmd in ('VOLT 5', 'VOLTAGE 5', 'SOUR:VOLT 5', ':SOURCE:VOLTAGE:LEVEL:IMM:AMPL 5',
                    'volt:lev 5', 'Sour:Volt:Imm 5'):
            self.v = 0
            self.assertEqual(self.eng.execute(cmd), '')
            self.assertEqual(self.v, 5.0, cmd)
        self.assertEqual(self.err(), '+0,"No error"')

    def test_query(self):
        self.eng.execute('VOLT 12.5')
        self.assertEqual(self.eng.execute('VOLT?'), '12.500')
        self.assertEqual(self.eng.execute('SOUR:VOLT:LEV:IMM:AMPL?'), '12.500')

    def test_min_max_def_and_suffix(self):
        self.eng.execute('VOLT MAX')
        self.assertEqual(self.v, 30)
        self.eng.execute('VOLT MIN')
        self.assertEqual(self.v, 0)
        self.eng.execute('VOLT 1500mV')
        self.assertAlmostEqual(self.v, 1.5)
        self.eng.execute('VOLT 2V')
        self.assertEqual(self.v, 2)
        self.eng.execute('VOLT DEF')
        self.assertEqual(self.v, 0)

    def test_out_of_range_is_error_not_clamp(self):
        self.eng.execute('VOLT 5')
        self.assertEqual(self.eng.execute('VOLT 31'), '')
        self.assertEqual(self.v, 5)
        self.assertTrue(self.err().startswith('-222,"Data out of range'))
        self.assertEqual(int(self.eng.execute('*ESR?')) & 0x10, 0x10)   # EXE

    def test_bad_suffix(self):
        self.eng.execute('VOLT 5A')
        self.assertTrue(self.err().startswith('-131,'))

    def test_undefined_header(self):
        self.assertEqual(self.eng.execute('FOO:BAR 1'), '')
        self.assertEqual(self.err(), '-113,"Undefined header;FOO:BAR"')
        self.assertEqual(int(self.eng.execute('*ESR?')) & 0x20, 0x20)   # CME

    def test_query_only_header_rejects_set(self):
        self.eng.execute('MEAS:VOLT 1')
        self.assertTrue(self.err().startswith('-113,'))

    def test_compound_and_path(self):
        self.assertEqual(self.eng.execute('MEAS:VOLT?;CURR?'), '4.999;0.100')
        self.assertEqual(self.eng.execute('VOLT 3;OUTP ON;VOLT?;OUTP?'), '3.000;1')
        self.assertEqual(self.eng.execute('SOUR:VOLT 4;CURR?'), '1.000')
        self.assertEqual(self.eng.execute('*IDN?;VOLT?'), 'ACME,X1,SN1,1.0;4.000')

    def test_error_does_not_stop_later_units(self):
        self.assertEqual(self.eng.execute('BOGUS;VOLT?'), f'{self.v:.3f}')
        self.assertTrue(self.err().startswith('-113,'))

    def test_boolean_forms(self):
        for s, want in (('ON', True), ('OFF', False), ('1', True), ('0', False)):
            self.eng.execute(f'OUTP {s}')
            self.assertEqual(self.on, want)
        self.eng.execute('OUTP MAYBE')
        self.assertTrue(self.err().startswith('-224,'))

    def test_missing_and_extra_params(self):
        with self.assertRaises(ScpiError):
            num('', 0, 1)

    def test_error_queue_overflow(self):
        for _ in range(25):
            self.eng.execute('NOPE')
        self.assertEqual(self.eng.execute('SYST:ERR:COUN?'), '20')
        errs = [self.err() for _ in range(20)]
        self.assertTrue(errs[-1].startswith('-350,'))
        self.assertEqual(self.err(), '+0,"No error"')

    def test_common(self):
        self.eng.execute('VOLT 7;OUTP ON')
        self.eng.execute('*RST')
        self.assertEqual((self.v, self.on), (0.0, False))
        self.assertEqual(self.eng.execute('*OPC?'), '1')
        self.eng.execute('NOPE')
        self.assertEqual(int(self.eng.execute('*STB?')) & 0x04, 0x04)   # EAV
        self.eng.execute('*CLS')
        self.assertEqual(self.eng.execute('*STB?'), '0')
        self.eng.execute('*ESE 32;*SRE 32')
        self.assertEqual(self.eng.execute('*ESE?;*SRE?'), '32;32')

    def test_questionable_latching(self):
        self.eng.execute('STAT:QUES:ENAB 1')
        self.assertEqual(self.eng.execute('STAT:QUES:COND?'), '0')
        self.ques = 1                                   # e.g. OV trips
        self.eng.sample_status()
        self.ques = 0                                   # and clears again
        self.assertEqual(self.eng.execute('STAT:QUES:COND?'), '0')
        self.assertEqual(self.eng.execute('STAT:QUES?'), '1')   # latched
        self.assertEqual(self.eng.execute('STAT:QUES?'), '0')   # read clears

    def test_syntax(self):
        self.eng.execute('VOLT 1,,2')
        self.assertTrue(self.err().startswith('-102,'))


class Helpers(unittest.TestCase):
    def test_choice(self):
        opts = {'CURRent': 'CC', 'VOLTage': 'CV', 'RESistance': 'CR', 'POWer': 'CP'}
        self.assertEqual(choice('curr', opts), 'CC')
        self.assertEqual(choice('RESISTANCE', opts), 'CR')
        with self.assertRaises(ScpiError):
            choice('CUR', opts)

    def test_string(self):
        self.assertEqual(string('"ab""c"'), 'ab"c')
        with self.assertRaises(ScpiError):
            string('abc')

    def test_ohm_mega(self):
        self.assertEqual(num('1MOHM', 0, 1e7, unit='OHM'), 1e6)
        self.assertEqual(num('500MA', 0, 5, unit='A'), 0.5)


if __name__ == '__main__':
    unittest.main()
