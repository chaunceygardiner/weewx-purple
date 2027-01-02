#
#    See the file LICENSE.txt for your full rights.
#
"""Hermetic tests for weewx-purple.  No network access: everything from the
fetch stack down is exercised with mocks, and the xtype SQL paths run
against an in-memory SQLite database."""

import ast
import calendar
import contextlib
import datetime
import html as html_module
import importlib.util
import io
import logging
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest

import configobj

from Cheetah.Compiler import Compiler
from Cheetah.NameMapper import NotFound
from Cheetah.Template import Template
from typing import Any, Dict, List
from unittest import mock

import weeutil.config
import weeutil.logger
import weeutil.weeutil
import weewx
import weewx.accum
import weewx.cheetahgenerator
import weewx.manager
import weewx.reportengine
import weewx.station
import weewx.tags
import weewx.units
import weewx.xtypes

import user.purple

from user.purple import AQI, Concentrations, Configuration, Purple, Source, past_spans

log = logging.getLogger(__name__)

# Set up logging using the defaults.
weeutil.logger.setup('test_config', {})

class Terminate(Exception):
    """Stands in for weewxd's shutdown exception: installed as the running
    weewxd's class for a test's duration by weewxd_running.  A service does
    not import weewxd, and neither does its test."""

class Impostor(Exception):
    """Another module's class that happens to be called Terminate."""
Impostor.__name__ = 'Terminate'

@contextlib.contextmanager
def weewxd_running(where='weewxd'):
    """A weewxd whose Terminate is this file's, in sys.modules under
    `where`: 'weewxd' as the console script has it, '__main__' as the
    script launch (the fleet's) has it."""
    if where == '__main__':
        with mock.patch.object(sys.modules['__main__'], 'Terminate', Terminate, create=True):
            yield
        return
    if 'weewxd' in sys.modules:           # the real one, imported by a test
        with mock.patch.object(sys.modules['weewxd'], 'Terminate', Terminate, create=True):
            yield
        return
    module = types.ModuleType('weewxd')
    setattr(module, 'Terminate', Terminate)
    sys.modules['weewxd'] = module
    try:
        yield
    finally:
        del sys.modules['weewxd']

VALID_PKT: Dict[str, Any] = {
    "SensorId":"44:17:93:1:9d:3",
    "DateTime":"2023/10/26T18:53:40z",
    "Geo":"PurpleAir-9d3",
    "Mem":20256,
    "memfrag":15,
    "memfb":17240,
    "memcs":800,
    "Id":57139,
    "lat":37.431599,
    "lon":-122.111000,
    "Adc":0.05,
    "loggingrate":15,
    "place":"outside",
    "version":"7.02",
    "uptime":683681,
    "rssi":-53,
    "period":120,
    "httpsuccess":11582,
    "httpsends":11582,
    "hardwareversion":"2.0",
    "hardwarediscovered":"2.0+BME280+PMSX003-B+PMSX003-A",
    "current_temp_f":69,
    "current_humidity":35,
    "current_dewpoint_f":40,
    "pressure":1022.92,
    "p25aqic_b":"rgb(19,230,0)",
    "pm2.5_aqi_b":21,
    "pm1_0_cf_1_b":3.00,
    "p_0_3_um_b":771.00,
    "pm2_5_cf_1_b":5.00,
    "p_0_5_um_b":218.00,
    "pm10_0_cf_1_b":6.00,
    "p_1_0_um_b":27.00,
    "pm1_0_atm_b":3.00,
    "p_2_5_um_b":4.00,
    "pm2_5_atm_b":5.00,
    "p_5_0_um_b":2.00,
    "pm10_0_atm_b":6.00,
    "p_10_0_um_b":1.00,
    "p25aqic":"rgb(19,230,0)",
    "pm2.5_aqi":21,
    "pm1_0_cf_1":3.00,
    "p_0_3_um":639.00,
    "pm2_5_cf_1":5.00,
    "p_0_5_um":194.00,
    "pm10_0_cf_1":5.00,
    "p_1_0_um":40.00,
    "pm1_0_atm":3.00,
    "p_2_5_um":1.00,
    "pm2_5_atm":5.00,
    "p_5_0_um":0.00,
    "pm10_0_atm":5.00,
    "p_10_0_um":0.00,
    "pa_latency":221,
    "response":201,
    "response_date":1698346362,
    "latency":286,
    "wlstate":"Connected",
    "status_0":2,
    "status_1":2,
    "status_2":2,
    "status_3":2,
    "status_4":0,
    "status_5":0,
    "status_6":2,
    "status_7":0,
    "status_8":0,
    "status_9":0,
    "ssid":"ellagirldog"}

def a_only_pkt() -> Dict[str, Any]:
    """A copy of VALID_PKT as an indoor (single-sensor) device would report
    it: no b-channel fields."""
    return {k: v for k, v in VALID_PKT.items()
            if not k.endswith('_b') and k != 'pm2.5_aqi_b' and k != 'p25aqic_b'}

class FakeResponse:
    """Just enough of requests.Response for collect_data."""
    def __init__(self, j, status_error=None):
        self._j = j
        self._status_error = status_error
    def raise_for_status(self):
        if self._status_error is not None:
            raise self._status_error
    def json(self):
        return self._j

class FakeDBManager:
    """Just enough of weewx.manager.Manager for the AQI xtype: a table name
    plus getSql/genSql running against a real SQLite connection, and the
    attributes that say whether the daily summaries can be used."""
    def __init__(self, conn, table_name='archive'):
        self.conn = conn
        self.table_name = table_name
        self.daykeys = {'pm2_5'}
        self.first_timestamp = None
        self.last_timestamp = None
    def getSql(self, sql, sqlargs=()):
        return self.conn.execute(sql, sqlargs).fetchone()
    def genSql(self, sql, sqlargs=()):
        yield from self.conn.execute(sql, sqlargs)

def make_cfg(sources=None, poll_secs=15, fresh_secs=120, concentrations=None):
    return Configuration(
        lock           = threading.Lock(),
        concentrations = concentrations,
        poll_secs      = poll_secs,
        fresh_secs     = fresh_secs,
        sources        = sources if sources is not None else [])

def make_source(name='Sensor1', is_proxy=False, enable=True, hostname='host', **kwargs):
    d = {'enable': enable, 'hostname': hostname}
    d.update(kwargs)
    return Source({name: d}, name, is_proxy)

#             U.S. EPA PM2.5 AQI (May 2024 AirNow TAD)
#
#  AQI Category  AQI Value  24-hr PM2.5
# Good             0 -  50    0.0 -   9.0
# Moderate        51 - 100    9.1 -  35.4
# USG            101 - 150   35.5 -  55.4
# Unhealthy      151 - 200   55.5 - 125.4
# Very Unhealthy 201 - 300  125.5 - 225.4
# Hazardous      301 - 500  225.5 - 325.4
#
# Above 325.4, AQI values continue past 500 on the same (Hazardous) slope;
# there is no upper cap.

class TestComputeAqi(unittest.TestCase):

    def test_good(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(0.0), 0)
        self.assertEqual(AQI.compute_pm2_5_aqi(6.0), 33)
        self.assertEqual(AQI.compute_pm2_5_aqi(9.0), 50)
        # 9.099 is truncated to 9.0
        self.assertEqual(AQI.compute_pm2_5_aqi(9.099), 50)

    def test_moderate(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(9.1), 51)
        self.assertEqual(AQI.compute_pm2_5_aqi(21.8), 75)
        self.assertEqual(AQI.compute_pm2_5_aqi(35.4), 100)
        self.assertEqual(AQI.compute_pm2_5_aqi(35.499), 100)

    def test_usg(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(35.5), 101)
        self.assertEqual(AQI.compute_pm2_5_aqi(45.4), 125)
        self.assertEqual(AQI.compute_pm2_5_aqi(55.4), 150)

    def test_unhealthy(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(55.5), 151)
        self.assertEqual(AQI.compute_pm2_5_aqi(90.5), 176)
        self.assertEqual(AQI.compute_pm2_5_aqi(125.4), 200)

    def test_very_unhealthy(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(125.5), 201)
        self.assertEqual(AQI.compute_pm2_5_aqi(175.4), 250)
        self.assertEqual(AQI.compute_pm2_5_aqi(225.4), 300)

    def test_hazardous(self):
        # Per the May 2024 AirNow TAD (breakpoint-table footnote 4), the
        # concentration for AQI 500 is 325.4: slope 199 AQI per 99.9 ug/m^3.
        self.assertEqual(AQI.compute_pm2_5_aqi(225.5), 301)
        self.assertEqual(AQI.compute_pm2_5_aqi(275.4), 400)
        self.assertEqual(AQI.compute_pm2_5_aqi(325.4), 500)

    def test_above_500_extrapolates_hazardous_slope(self):
        # The TAD FAQ: values above 500 are "based on the same linear slope
        # as the AQI values between 301 and 500".  No upper cap.
        self.assertEqual(AQI.compute_pm2_5_aqi(375.0), 599)
        self.assertEqual(AQI.compute_pm2_5_aqi(425.0), 698)
        self.assertEqual(AQI.compute_pm2_5_aqi(1000.0), 1844)

    def test_negative_concentration_maps_to_zero(self):
        # A (bogus) negative concentration must not map below 0.
        self.assertEqual(AQI.compute_pm2_5_aqi(-5.0), 0)

class TestComputeAqiColor(unittest.TestCase):

    GREEN  = 228 << 8
    YELLOW = (255 << 16) + (255 << 8)
    ORANGE = (255 << 16) + (126 << 8)
    RED    = 255 << 16
    PURPLE = (143 << 16) + (63 << 8) + 151
    MAROON = (126 << 16) + 35

    def test_category_boundaries(self):
        for aqi, expected in [
                (  0, self.GREEN),  ( 25, self.GREEN),  ( 50, self.GREEN),
                ( 51, self.YELLOW), ( 75, self.YELLOW), (100, self.YELLOW),
                (101, self.ORANGE), (125, self.ORANGE), (150, self.ORANGE),
                (151, self.RED),    (175, self.RED),    (200, self.RED),
                (201, self.PURPLE), (250, self.PURPLE), (300, self.PURPLE),
                (301, self.MAROON), (400, self.MAROON), (500, self.MAROON),
                # Above 500 is still Hazardous/Maroon.
                (501, self.MAROON), (750, self.MAROON)]:
            self.assertEqual(AQI.compute_pm2_5_aqi_color(aqi), expected,
                             'wrong color for AQI %d' % aqi)

class TestEpaCorrection(unittest.TestCase):
    # 2021 EPA Correction
    # Low Concentration PAcf_1 <= 343 ug/m^3 : PM2.5 = 0.52 x PAcf_1 - 0.086 x RH + 5.75
    # High Concentration PAcf_1 > 343 ug/m^3 : PM2.5 = 0.46 x PAcf_1 + 3.93 x 10**-4 x PAcf_1**2 + 2.97

    def test_zero_concentration(self):
        self.assertEqual(AQI.compute_pm2_5_us_epa_correction(0.0, 0.0, 0, 96), 5.75)
        self.assertAlmostEqual(AQI.compute_pm2_5_us_epa_correction(0.0, 0.0, 21, 96), 3.944)

    def test_low_concentration(self):
        self.assertAlmostEqual(AQI.compute_pm2_5_us_epa_correction(118.0, 98.0, 95, 20), 53.74)

    def test_high_concentration(self):
        self.assertAlmostEqual(AQI.compute_pm2_5_us_epa_correction(395.0, 405.0, 95, 20), 249.85)

    def test_channels_are_averaged(self):
        self.assertAlmostEqual(
            AQI.compute_pm2_5_us_epa_correction(10.0, 20.0, 40, 70),
            AQI.compute_pm2_5_us_epa_correction(15.0, 15.0, 40, 70))

    def test_boundary_at_343(self):
        # Exactly 343 belongs to the low-concentration branch.
        self.assertAlmostEqual(
            AQI.compute_pm2_5_us_epa_correction(343.0, 343.0, 40, 70),
            0.52 * 343.0 - 0.086 * 40 + 5.75)
        # Just above 343 uses the high-concentration branch.
        self.assertAlmostEqual(
            AQI.compute_pm2_5_us_epa_correction(343.2, 343.2, 40, 70),
            0.46 * 343.2 + 3.93 * 10**-4 * 343.2**2 + 2.97)

    def test_never_negative(self):
        # High humidity at zero concentration would come out negative.
        self.assertEqual(AQI.compute_pm2_5_us_epa_correction(0.0, 0.0, 90, 70), 0.0)

class TestCheckType(unittest.TestCase):

    def test_matching_types(self):
        ok, _ = user.purple.check_type({'a': 1, 'b': 2}, int, ['a', 'b'])
        self.assertTrue(ok)
        ok, _ = user.purple.check_type({'a': 1.5}, float, ['a'])
        self.assertTrue(ok)

    def test_int_acceptable_where_float_expected(self):
        # JSON parses "5" as int; a whole-number concentration is still sane.
        ok, _ = user.purple.check_type({'a': 5}, float, ['a'])
        self.assertTrue(ok)

    def test_bool_never_acceptable(self):
        ok, reason = user.purple.check_type({'a': True}, int, ['a'])
        self.assertFalse(ok, reason)

    def test_nan_and_infinity_never_acceptable(self):
        """Python's JSON parser turns NaN and Infinity into floats, and the
        EPA correction and the AQI raise on (or are poisoned by) them."""
        for bad in (float('nan'), float('inf'), float('-inf')):
            with self.subTest(value=bad):
                ok, reason = user.purple.check_type({'a': bad}, float, ['a'])
                self.assertFalse(ok)
                self.assertEqual(reason, 'a is not a finite number: %s' % bad)

    def test_an_int_too_large_for_a_float_never_acceptable(self):
        """JSON integers have no size limit, and one past a float's range
        raises OverflowError in float arithmetic -- for an int field too,
        since humidity and temperature feed the EPA correction."""
        for t in (float, int):
            with self.subTest(type=t):
                ok, reason = user.purple.check_type({'a': 10**400}, t, ['a'])
                self.assertFalse(ok)
                self.assertEqual(reason, 'a is too large for a float')
        ok, reason = user.purple.check_type({'a': 10**300}, float, ['a'])
        self.assertTrue(ok, reason)

    def test_wrong_type(self):
        ok, reason = user.purple.check_type({'a': 'nan'}, int, ['a'])
        self.assertFalse(ok)
        self.assertEqual(reason, "a is not an instance of <class 'int'>: nan")
        ok, _ = user.purple.check_type({'a': 1.5}, int, ['a'])
        self.assertFalse(ok)

    def test_missing_key(self):
        ok, reason = user.purple.check_type({'a': 1}, int, ['a', 'zz'])
        self.assertFalse(ok)
        self.assertIn('could not find key', reason)

class TestTwentyFoldDelta(unittest.TestCase):

    def test_zero_skips_check(self):
        self.assertFalse(user.purple.exhibits_twenty_fold_delta(0.0, 100.0))
        self.assertFalse(user.purple.exhibits_twenty_fold_delta(100.0, 0.0))

    def test_agreeing_sensors(self):
        self.assertFalse(user.purple.exhibits_twenty_fold_delta(5.0, 6.0))
        self.assertFalse(user.purple.exhibits_twenty_fold_delta(50.0, 900.0))

    def test_disagreeing_sensors_both_directions(self):
        self.assertTrue(user.purple.exhibits_twenty_fold_delta(1.0, 25.0))
        self.assertTrue(user.purple.exhibits_twenty_fold_delta(25.0, 1.0))

    def test_too_low_to_matter(self):
        # 20-fold apart, but absolute delta < 10.
        self.assertFalse(user.purple.exhibits_twenty_fold_delta(0.4, 9.0))

class TestIsSane(unittest.TestCase):

    def test_valid_outdoor_packet(self):
        ok, reason = user.purple.is_sane(VALID_PKT)
        self.assertTrue(ok, reason)

    def test_valid_indoor_packet(self):
        # Single sensor: no b-channel fields at all.
        ok, reason = user.purple.is_sane(a_only_pkt())
        self.assertTrue(ok, reason)

    def test_non_finite_or_huge_readings_are_rejected(self):
        """End to end through is_sane: a NaN concentration, and a humidity
        too large for a float -- each of which would raise in the EPA
        correction -- are turned away at the gate.  (The humidity is caught
        by the type check, before its range is asked.)"""
        for field, value in (('pm2_5_cf_1', float('nan')), ('pm2_5_cf_1_b', float('inf')),
                             ('current_humidity', 10**400)):
            with self.subTest(field=field):
                bad_pkt = VALID_PKT.copy()
                bad_pkt[field] = value
                ok, reason = user.purple.is_sane(bad_pkt)
                self.assertFalse(ok)
                self.assertTrue(reason.startswith(field + ' is '), reason)

    def test_a_concentration_above_the_ceiling_is_rejected(self):
        """A finite but absurd concentration passes the type check, then
        overflows when the EPA correction squares it.  Each PM field, on
        either sensor, is turned away above PM_CEILING; one at the ceiling
        is still a reading."""
        for field in user.purple.PM_FIELDS + [n + '_b' for n in user.purple.PM_FIELDS]:
            with self.subTest(field=field):
                bad_pkt = VALID_PKT.copy()
                bad_pkt[field] = 1e200
                ok, reason = user.purple.is_sane(bad_pkt)
                self.assertFalse(ok)
                self.assertTrue(reason.startswith(field + ' is above 1000000'), reason)
        at_ceiling = VALID_PKT.copy()
        for field in ('pm2_5_cf_1', 'pm2_5_cf_1_b'):
            at_ceiling[field] = user.purple.PM_CEILING
        ok, reason = user.purple.is_sane(at_ceiling)
        self.assertTrue(ok, reason)
        # And at the ceiling it computes: no overflow in the correction.
        self.assertGreater(AQI.compute_pm2_5_us_epa_correction(
            user.purple.PM_CEILING, user.purple.PM_CEILING, 40, 70), 0)

    def test_a_b_field_is_checked_without_pm2_5_aqi_b(self):
        """get_concentrations and the archive-record builder take each _b
        field that is present, whether or not pm2.5_aqi_b came with it, so
        each one present is checked the same way.  A reading that carries
        a single sane _b field is still a reading."""
        def channel_a_only(**b_fields):
            pkt = {k: v for k, v in VALID_PKT.items()
                   if not k.endswith('_b') and k not in ('pm2.5_aqi_b', 'p25aqic_b')}
            pkt.update(b_fields)
            return pkt
        for field, value, reason in (
                ('pm2_5_cf_1_b', 1e300, 'pm2_5_cf_1_b is above 1000000: 1e+300'),
                ('pm1_0_atm_b', float('nan'), 'pm1_0_atm_b is not a finite number: nan'),
                ('pm10_0_atm_b', -5.0, 'pm10_0_atm_b is negative: -5.0'),
                ('p_0_3_um_b', 'x', "p_0_3_um_b is not an instance of <class 'float'>: x")):
            with self.subTest(field=field):
                ok, got = user.purple.is_sane(channel_a_only(**{field: value}))
                self.assertFalse(ok)
                self.assertEqual(got, reason)
        ok, got = user.purple.is_sane(channel_a_only(pm1_0_atm_b=3.0))
        self.assertTrue(ok, got)

    def test_the_sensors_must_agree_without_pm2_5_aqi_b(self):
        """A channel B that disagrees wildly with channel A is turned away
        whether or not pm2.5_aqi_b came with it -- otherwise 5 and 500 were
        averaged into a pm2_5 near 131 (AQI about 200) -- and on the atm
        fields that pm1_0 and pm10_0 are averaged from, too."""
        pkt = {k: v for k, v in VALID_PKT.items()
               if not k.endswith('_b') and k not in ('pm2.5_aqi_b', 'p25aqic_b')}
        for field in user.purple.AGREEMENT_FIELDS:
            with self.subTest(field=field):
                bad_pkt = dict(pkt)
                bad_pkt[field] = 5.0
                bad_pkt[field + '_b'] = 500.0
                ok, reason = user.purple.is_sane(bad_pkt)
                self.assertFalse(ok)
                self.assertEqual(reason, 'Sensors disagree wildly for %s (5.000000, 500.000000)' % field)
        full = VALID_PKT.copy()
        full['pm10_0_atm_b'] = full['pm10_0_atm'] * 30 + 20
        ok, reason = user.purple.is_sane(full)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith('Sensors disagree wildly for pm10_0_atm '), reason)

    def test_a_second_channel_must_be_whole(self):
        """A sensor that reports pm2.5_aqi_b must report every channel-B
        field; the message is the one a missing field has always given."""
        bad_pkt = VALID_PKT.copy()
        del bad_pkt['p_0_5_um_b']
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertEqual(reason, "check_type: could not find key: 'p_0_5_um_b'")
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2.5_aqi_b'] = 21.5
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)

    def test_a_negative_concentration_is_rejected(self):
        """The sensor cannot count fewer than no particles.  Each PM field,
        on either sensor, is turned away below 0; 0 itself is a reading."""
        for field in user.purple.PM_FIELDS + [n + '_b' for n in user.purple.PM_FIELDS]:
            with self.subTest(field=field):
                bad_pkt = VALID_PKT.copy()
                bad_pkt[field] = -3.0
                ok, reason = user.purple.is_sane(bad_pkt)
                self.assertFalse(ok)
                self.assertEqual(reason, '%s is negative: -3.0' % field)
        clean = VALID_PKT.copy()
        for field in user.purple.PM_FIELDS + [n + '_b' for n in user.purple.PM_FIELDS]:
            clean[field] = 0.0
        ok, reason = user.purple.is_sane(clean)
        self.assertTrue(ok, reason)

    def test_humidity_outside_0_to_100_is_rejected(self):
        """Relative humidity feeds the EPA correction; a garbage value drives
        the corrected pm2_5 to 0, which would be stored as clean air."""
        for humidity in (-1, 101, 10**20):
            with self.subTest(humidity=humidity):
                bad_pkt = VALID_PKT.copy()
                bad_pkt['current_humidity'] = humidity
                ok, reason = user.purple.is_sane(bad_pkt)
                self.assertFalse(ok)
                self.assertEqual(reason, 'current_humidity is outside 0 to 100: %s' % humidity)
        for humidity in (0, 100):
            with self.subTest(humidity=humidity):
                good_pkt = VALID_PKT.copy()
                good_pkt['current_humidity'] = humidity
                ok, reason = user.purple.is_sane(good_pkt)
                self.assertTrue(ok, reason)

    def test_missing_datetime(self):
        bad_pkt = VALID_PKT.copy()
        del bad_pkt['DateTime']
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('DateTime not found', reason)

    def test_bad_datetime(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['DateTime'] = 'xyz'
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertEqual(reason, 'DateTime is not an instance of datetime: xyz')

    def test_non_string_datetime(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['DateTime'] = 1698346420
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('not a string', reason)

    def test_bad_pressure(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pressure'] = 'nan'
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('pressure', reason)

    def test_bad_b_channel_concentration(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2_5_atm_b'] = 'nan'
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('pm2_5_atm_b', reason)

    def test_bad_b_channel_aqi(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2.5_aqi_b'] = 21.5
        ok, _ = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)

    def test_no_environmental_fields_at_all(self):
        # Sensor with a failed/absent BME280: no temp, humidity, dewpoint or
        # pressure.  Reported as a dead chip, not as a bare missing key.
        bad_pkt = VALID_PKT.copy()
        for field in ['current_temp_f','current_humidity','current_dewpoint_f','pressure']:
            del bad_pkt[field]
        bad_pkt['hardwarediscovered'] = '2.0+PMSX003-B+PMSX003-A'
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('has the BME280 failed?', reason)
        self.assertIn('2.0+PMSX003-B+PMSX003-A', reason)

    def test_no_environmental_fields_and_no_hardwarediscovered(self):
        bad_pkt = VALID_PKT.copy()
        for field in ['current_temp_f','current_humidity','current_dewpoint_f','pressure']:
            del bad_pkt[field]
        bad_pkt.pop('hardwarediscovered', None)
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('<not reported>', reason)

    def test_some_environmental_fields_still_reports_missing_key(self):
        # Only humidity missing: the BME280 is alive, so keep the precise reason.
        bad_pkt = VALID_PKT.copy()
        del bad_pkt['current_humidity']
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertEqual(reason, "check_type: could not find key: 'current_humidity'")

    def test_bad_temp(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['current_temp_f'] = 'nan'
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertEqual(reason, "current_temp_f is not an instance of <class 'int'>: nan")

    def test_nan_concentration(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2_5_cf_1'] = 'nan'
        ok, _ = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)

    def test_whole_number_concentration_is_sane(self):
        # JSON parses a whole number as int; that must not fail the check.
        pkt = VALID_PKT.copy()
        pkt['pm2_5_cf_1'] = 5
        ok, reason = user.purple.is_sane(pkt)
        self.assertTrue(ok, reason)

    def test_non_integer_aqi(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2.5_aqi'] = 21.5
        ok, _ = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)

    def test_disagreeing_sensors(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2_5_cf_1'] = 1.0
        bad_pkt['pm2_5_cf_1_b'] = 25.0
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok, reason)
        self.assertEqual(reason, 'Sensors disagree wildly for pm2_5_cf_1 (1.000000, 25.000000)')

    def test_disagreeing_sensors_pm1_0(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm1_0_cf_1'] = 1.0
        bad_pkt['pm1_0_cf_1_b'] = 30.0
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('pm1_0_cf_1', reason)

    def test_disagreeing_sensors_pm10_0(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm10_0_cf_1'] = 1.0
        bad_pkt['pm10_0_cf_1_b'] = 40.0
        ok, reason = user.purple.is_sane(bad_pkt)
        self.assertFalse(ok)
        self.assertIn('pm10_0_cf_1', reason)

    def test_disagreement_too_low_to_matter(self):
        bad_pkt = VALID_PKT.copy()
        bad_pkt['pm2_5_cf_1'] = 0.000001
        ok, _ = user.purple.is_sane(bad_pkt)
        self.assertTrue(ok)

class TestDatetimeFromReading(unittest.TestCase):

    def test_utc_z_suffix(self):
        dt = user.purple.datetime_from_reading('2023/10/26T18:53:40z')
        self.assertEqual(
            dt.timestamp(),
            datetime.datetime(2023, 10, 26, 18, 53, 40,
                              tzinfo=datetime.timezone.utc).timestamp())

class TestPopulateRecord(unittest.TestCase):

    TS = 1698346420.0

    def test_basic_fields(self):
        record = user.purple.populate_record(self.TS, VALID_PKT.copy())
        self.assertEqual(record['dateTime'], self.TS)
        self.assertEqual(record['usUnits'], weewx.US)
        self.assertEqual(record['current_temp_f'], 69)
        self.assertEqual(record['current_humidity'], 35)
        self.assertEqual(record['current_dewpoint_f'], 40)
        self.assertEqual(record['pm2_5_cf_1'], 5.00)
        self.assertEqual(record['pm2_5_cf_1_b'], 5.00)

    def test_pressure_converted_to_us_units(self):
        record = user.purple.populate_record(self.TS, VALID_PKT.copy())
        expected = weewx.units.convertStd((1022.92, 'mbar', 'group_pressure'), weewx.US)[0]
        self.assertAlmostEqual(record['purple_pressure'], expected)

    def test_missing_pressure_tolerated(self):
        pkt = VALID_PKT.copy()
        del pkt['pressure']
        record = user.purple.populate_record(self.TS, pkt)
        self.assertNotIn('purple_pressure', record)

    def test_a_and_b_averaged(self):
        pkt = VALID_PKT.copy()
        pkt['pm2_5_cf_1'] = 4.0
        pkt['pm2_5_cf_1_b'] = 6.0
        record = user.purple.populate_record(self.TS, pkt)
        self.assertEqual(record['pm2_5_cf_1_avg'], 5.0)

    def test_a_only_no_averages(self):
        record = user.purple.populate_record(self.TS, a_only_pkt())
        self.assertNotIn('pm2_5_cf_1_avg', record)
        self.assertNotIn('pm2_5_cf_1_b', record)

class TestCollectData(unittest.TestCase):

    def test_successful_fetch(self):
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse(VALID_PKT.copy())) as m:
            record = user.purple.collect_data('192.0.2.7', 80, 10)
        m.assert_called_once()
        self.assertIsNotNone(record)
        expected_ts = user.purple.datetime_from_reading(VALID_PKT['DateTime']).timestamp()
        self.assertEqual(record['dateTime'], expected_ts)
        self.assertEqual(record['pm2_5_cf_1'], 5.00)

    def test_insane_reading_returns_none(self):
        pkt = VALID_PKT.copy()
        pkt['pm2_5_cf_1'] = 'nan'
        with mock.patch('user.purple.requests.get', return_value=FakeResponse(pkt)):
            self.assertIsNone(user.purple.collect_data('192.0.2.7', 80, 10))

    def test_connection_error_returns_none(self):
        import requests
        with mock.patch('user.purple.requests.get',
                        side_effect=requests.exceptions.ConnectionError('no route')):
            self.assertIsNone(user.purple.collect_data('192.0.2.7', 80, 10))

    def test_http_error_returns_none(self):
        import requests
        resp = FakeResponse(None, status_error=requests.exceptions.HTTPError('500'))
        with mock.patch('user.purple.requests.get', return_value=resp):
            self.assertIsNone(user.purple.collect_data('192.0.2.7', 80, 10))

    @staticmethod
    def setup_mode_sensor(url, timeout):
        """A PurpleAir whose WAN is down: a request addressed by name is
        redirected to its PurpleAir-xxxx.lan name, which does not resolve;
        one addressed by IP gets the reading."""
        import requests
        host = url.split('/')[2].split(':')[0]
        if host != '192.0.2.7':
            raise requests.exceptions.ConnectionError(
                "Failed to resolve 'purpleair-10c2.lan'")
        return FakeResponse(VALID_PKT.copy())

    def test_sensor_in_setup_mode_is_read_by_address(self):
        with mock.patch('user.purple.socket.gethostbyname', return_value='192.0.2.7') as dns, \
             mock.patch('user.purple.requests.get', side_effect=self.setup_mode_sensor) as get:
            record = user.purple.collect_data('purple-air', 80, 10)
        dns.assert_called_once_with('purple-air')
        self.assertEqual(get.call_args.kwargs['url'], 'http://192.0.2.7:80/json')
        self.assertIsNotNone(record)
        self.assertEqual(record['pm2_5_cf_1'], 5.00)

    def test_proxy_is_read_by_name(self):
        with mock.patch('user.purple.socket.gethostbyname') as dns, \
             mock.patch('user.purple.requests.get',
                        return_value=FakeResponse(VALID_PKT.copy())) as get:
            self.assertIsNotNone(user.purple.collect_data('proxy1', 8000, 1, True))
        dns.assert_not_called()
        self.assertEqual(get.call_args.kwargs['url'], 'http://proxy1:8000/json')

    def test_unresolvable_sensor_returns_none(self):
        with mock.patch('user.purple.socket.gethostbyname',
                        side_effect=socket.gaierror(-2, 'Name or service not known')), \
             mock.patch('user.purple.requests.get') as get:
            self.assertIsNone(user.purple.collect_data('purple-air', 80, 10))
        get.assert_not_called()

class TestTerminatePassThrough(unittest.TestCase):
    """weewxd stops by raising Terminate from its SIGTERM handler inside
    whatever the main thread is executing.  The broad exception handlers on
    main-thread paths must hand it back."""

    def setUp(self):
        running = weewxd_running()
        running.__enter__()
        self.addCleanup(running.__exit__, None, None, None)

    def test_reraise_if_terminate(self):
        with self.assertRaises(Terminate):
            user.purple.reraise_if_terminate(Terminate())
        # Any other exception is not re-raised.
        self.assertIsNone(user.purple.reraise_if_terminate(ValueError()))

    def test_the_shutdown_is_the_running_weewxds_terminate(self):
        """Asked of the running weewxd's class, as a script (__main__) or
        the console script (weewxd); a subclass is still the shutdown, and
        a different class that is merely NAMED Terminate is not."""
        for where in ('__main__', 'weewxd'):
            with self.subTest(where=where), weewxd_running(where):
                with self.assertRaises(Terminate):
                    user.purple.reraise_if_terminate(type('Subclass', (Terminate,), {})())
                self.assertIsNone(user.purple.reraise_if_terminate(Impostor()))
                self.assertIsNone(user.purple.reraise_if_terminate(ValueError('Terminate')))

    def test_nothing_is_the_shutdown_with_no_weewxd_running(self):
        """weectl report run, or a test with no weewxd: nothing raises it."""
        self.doCleanups()     # leave the weewxd setUp installed
        if 'weewxd' in sys.modules:
            self.skipTest('the real weewxd is loaded in this run')
        self.assertIsNone(user.purple.reraise_if_terminate(Terminate()))

    def test_the_installed_weewxds_terminate_is_the_shutdown(self):
        """Against the real thing, not the stand-in: the venv's weewxd,
        imported, defines the class weewxd's main loop catches, and
        reraise_if_terminate re-raises it.  A WeeWX release that moved or
        renamed the class would otherwise return the extension to swallowing
        SIGTERM with every other test green."""
        self.doCleanups()     # drop the stand-in; ask the real weewxd
        import weewxd
        self.assertIs(sys.modules['weewxd'], weewxd)
        self.assertTrue(issubclass(weewxd.Terminate, Exception))
        with self.assertRaises(weewxd.Terminate):
            user.purple.reraise_if_terminate(weewxd.Terminate())
        self.assertIsNone(user.purple.reraise_if_terminate(Terminate()))

    def test_collect_data_passes_terminate_through(self):
        with mock.patch('user.purple.requests.get', side_effect=Terminate()):
            with self.assertRaises(Terminate):
                user.purple.collect_data('192.0.2.7', 80, 10)

    def test_collect_data_swallows_other_exceptions(self):
        with mock.patch('user.purple.requests.get', side_effect=RuntimeError('boom')):
            self.assertIsNone(user.purple.collect_data('192.0.2.7', 80, 10))

    def test_check_type_passes_terminate_through(self):
        class Exploder:
            def __getitem__(self, key):
                raise Terminate()
        with self.assertRaises(Terminate):
            user.purple.check_type(Exploder(), int, ['x'])

    def test_check_type_swallows_other_exceptions(self):
        class Exploder:
            def __getitem__(self, key):
                raise RuntimeError('boom')
        ok, reason = user.purple.check_type(Exploder(), int, ['x'])
        self.assertFalse(ok)
        self.assertIn('exception', reason)

class TestConfigureSources(unittest.TestCase):

    def test_proxies_then_sensors_in_order(self):
        config = {
            'Sensor1': {'enable': True,  'hostname': 's1'},
            'Sensor2': {'enable': False, 'hostname': 's2'},
            'Proxy1':  {'enable': True,  'hostname': 'p1'},
        }
        sources = Purple.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['p1', 's1', 's2'])
        self.assertTrue(sources[0].is_proxy)
        self.assertFalse(sources[1].is_proxy)

    def test_numbering_must_be_consecutive(self):
        config = {
            'Sensor1': {'enable': True, 'hostname': 's1'},
            'Sensor3': {'enable': True, 'hostname': 's3'},
        }
        sources = Purple.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['s1'])

    def test_defaults(self):
        sensor = make_source('Sensor1', is_proxy=False)
        self.assertEqual(sensor.port, 80)
        # A sensor's own processor is slow and easily overwhelmed, so it gets
        # more room than a proxy.  install.py shows this same value commented
        # out, and TestInstallerConfig pins the two together.
        self.assertEqual(sensor.timeout, 15)
        proxy = make_source('Proxy1', is_proxy=True)
        self.assertEqual(proxy.port, 8000)
        # A proxy answers from its own database on the local network, and its
        # timeout also bounds the archive backfill on the main thread.
        self.assertEqual(proxy.timeout, 1)
        # enable defaults to False, and parses strings.
        s = Source({'Sensor1': {'hostname': 'h'}}, 'Sensor1', False)
        self.assertFalse(s.enable)
        s = Source({'Sensor1': {'hostname': 'h', 'enable': 'true'}}, 'Sensor1', False)
        self.assertTrue(s.enable)

class TestGetConcentrations(unittest.TestCase):

    @staticmethod
    def fresh_record(**overrides):
        record = {
            'dateTime': time.time() - 10,
            'pm1_0_atm': 2.0,
            'pm10_0_atm': 4.0,
            'pm2_5_cf_1': 3.0,
            'current_temp_f': 70,
            'current_humidity': 40,
        }
        record.update(overrides)
        return record

    def test_single_sensor(self):
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record()
        with mock.patch('user.purple.collect_data', return_value=record):
            c = user.purple.get_concentrations(cfg)
        self.assertIsNotNone(c)
        self.assertEqual(c.timestamp, int(record['dateTime']))
        self.assertEqual(c.pm1_0, 2.0)
        self.assertEqual(c.pm10_0, 4.0)
        self.assertEqual(c.pm2_5_cf_1, 3.0)
        self.assertIsNone(c.pm2_5_cf_1_b)

    def test_b_channel_averaged(self):
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record(pm1_0_atm_b=4.0, pm10_0_atm_b=6.0, pm2_5_cf_1_b=5.0)
        with mock.patch('user.purple.collect_data', return_value=record):
            c = user.purple.get_concentrations(cfg)
        self.assertEqual(c.pm1_0, 3.0)     # (2 + 4) / 2
        self.assertEqual(c.pm10_0, 5.0)    # (4 + 6) / 2
        self.assertEqual(c.pm2_5_cf_1, 3.0)    # cf_1 channels are NOT averaged here;
        self.assertEqual(c.pm2_5_cf_1_b, 5.0)  # the EPA correction averages them.

    def test_a_partial_b_channel_is_taken_field_by_field(self):
        """populate_record copies the _b fields one by one, so a record can
        carry pm1_0_atm_b without pm2_5_cf_1_b.  This runs on the main thread
        at startup, where a KeyError would stop weewxd from starting."""
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record(pm1_0_atm_b=4.0)
        with mock.patch('user.purple.collect_data', return_value=record):
            c = user.purple.get_concentrations(cfg)
        self.assertEqual(c.pm1_0, 3.0)       # (2 + 4) / 2
        self.assertEqual(c.pm10_0, 4.0)      # no pm10_0_atm_b: A alone
        self.assertIsNone(c.pm2_5_cf_1_b)    # no pm2_5_cf_1_b

    def test_disabled_source_skipped(self):
        s1 = make_source('Sensor1', enable=False, hostname='s1')
        s2 = make_source('Sensor2', hostname='s2')
        cfg = make_cfg(sources=[s1, s2])
        with mock.patch('user.purple.collect_data',
                        return_value=self.fresh_record()) as m:
            c = user.purple.get_concentrations(cfg)
        self.assertIsNotNone(c)
        m.assert_called_once()
        self.assertEqual(m.call_args[0][0], 's2')

    def test_failing_source_falls_through_to_next(self):
        s1 = make_source('Sensor1', hostname='s1')
        s2 = make_source('Sensor2', hostname='s2')
        cfg = make_cfg(sources=[s1, s2])
        with mock.patch('user.purple.collect_data',
                        side_effect=[None, self.fresh_record()]) as m:
            c = user.purple.get_concentrations(cfg)
        self.assertIsNotNone(c)
        self.assertEqual(m.call_count, 2)

    def test_stale_reading_ignored(self):
        # With fresh_secs 120 and poll_secs 15, the cutoff is 100s.
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record(dateTime=time.time() - 101)
        with mock.patch('user.purple.collect_data', return_value=record):
            self.assertIsNone(user.purple.get_concentrations(cfg))

    def test_reading_within_cutoff_accepted(self):
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record(dateTime=time.time() - 99)
        with mock.patch('user.purple.collect_data', return_value=record):
            self.assertIsNotNone(user.purple.get_concentrations(cfg))

    def test_no_sources_respond(self):
        cfg = make_cfg(sources=[make_source()])
        with mock.patch('user.purple.collect_data', return_value=None):
            self.assertIsNone(user.purple.get_concentrations(cfg))

class TestNewLoopPacket(unittest.TestCase):

    @staticmethod
    def make_purple(concentrations, sources=None):
        # Build a Purple without running __init__ (which needs an engine
        # and does a synchronous fetch).
        p = Purple.__new__(Purple)
        p.cfg = make_cfg(sources=sources, concentrations=concentrations)
        p.stale_since = None
        p.archive_interval = 300
        p.injections = {obs: [] for obs in user.purple.PM_OBS}
        p.injection_retention_secs = 600
        p.proxy_retry_after = {}
        return p

    @staticmethod
    def fresh_concentrations(**overrides):
        kwargs = dict(
            timestamp        = time.time(),
            pm1_0            = 3.0,
            pm10_0           = 5.0,
            pm2_5_cf_1       = 10.0,
            pm2_5_cf_1_b     = 12.0,
            current_temp_f   = 70,
            current_humidity = 40)
        kwargs.update(overrides)
        return Concentrations(**kwargs)

    def test_fields_inserted(self):
        p = self.make_purple(self.fresh_concentrations())
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertEqual(event.packet['pm1_0'], 3.0)
        self.assertEqual(event.packet['pm10_0'], 5.0)
        expected_pm2_5 = AQI.compute_pm2_5_us_epa_correction(10.0, 12.0, 40, 70)
        self.assertAlmostEqual(event.packet['pm2_5'], expected_pm2_5)
        self.assertEqual(event.packet['pm2_5_aqi'],
                         AQI.compute_pm2_5_aqi(expected_pm2_5))
        self.assertEqual(event.packet['pm2_5_aqi_color'],
                         AQI.compute_pm2_5_aqi_color(event.packet['pm2_5_aqi']))

    def test_zero_degrees_f_still_inserts_pm2_5(self):
        # Regression: a temperature of 0 was falsy and dropped pm2_5.
        p = self.make_purple(self.fresh_concentrations(current_temp_f=0))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertIn('pm2_5', event.packet)

    def test_missing_b_channel_duplicates_a(self):
        p = self.make_purple(self.fresh_concentrations(pm2_5_cf_1_b=None))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertAlmostEqual(event.packet['pm2_5'],
                               AQI.compute_pm2_5_us_epa_correction(10.0, 10.0, 40, 70))

    def test_missing_pm1_0_skipped(self):
        p = self.make_purple(self.fresh_concentrations(pm1_0=None))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertNotIn('pm1_0', event.packet)
        self.assertIn('pm2_5', event.packet)
        self.assertIn('pm10_0', event.packet)

    def test_missing_pm10_0_skipped(self):
        p = self.make_purple(self.fresh_concentrations(pm10_0=None))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertNotIn('pm10_0', event.packet)
        self.assertIn('pm2_5', event.packet)

    def test_missing_humidity_drops_pm2_5_only(self):
        # The EPA correction needs humidity; without it no pm2_5 (and hence
        # no AQI), but the uncorrected fields still go in.
        p = self.make_purple(self.fresh_concentrations(current_humidity=None))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertNotIn('pm2_5', event.packet)
        self.assertNotIn('pm2_5_aqi', event.packet)
        self.assertNotIn('pm2_5_aqi_color', event.packet)
        self.assertIn('pm1_0', event.packet)
        self.assertIn('pm10_0', event.packet)

    def test_stale_concentrations_not_inserted(self):
        p = self.make_purple(self.fresh_concentrations(timestamp=time.time() - 121))
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertEqual(event.packet, {})

    def test_no_concentrations_not_inserted(self):
        p = self.make_purple(None)
        event = types.SimpleNamespace(packet={})
        p.new_loop_packet(event)
        self.assertEqual(event.packet, {})

    def test_an_outage_is_logged_once_each_way_with_its_length(self):
        """ERROR when the readings go stale, nothing more while they stay
        stale, INFO with how long it lasted when a fresh one arrives, so an
        outage reads whole from the recovery line even when the ERROR line
        is in an earlier log."""
        clock = [1_000_000.0]
        p = self.make_purple(self.fresh_concentrations(timestamp=clock[0] - 121))
        with mock.patch.object(user.purple.time, 'time', lambda: clock[0]), \
                self.assertLogs('user.purple', level='INFO') as logs:
            for _ in range(13):                 # stale a minute apart
                p.new_loop_packet(types.SimpleNamespace(packet={}))
                clock[0] += 60
            with p.cfg.lock:
                p.cfg.concentrations = self.fresh_concentrations(timestamp=clock[0])
            p.new_loop_packet(types.SimpleNamespace(packet={}))
        self.assertEqual(logs.output, [
            'ERROR:user.purple:Found no fresh concentrations to insert.',
            'INFO:user.purple:Fresh concentrations available again after 13 min.'])
        self.assertIsNone(p.stale_since)

class TestInjectionTally(unittest.TestCase):
    """What this extension put into loop packets is the only evidence at
    hand that an archive period's accumulator has anything in it."""

    def make_purple(self):
        return TestNewLoopPacket.make_purple(
            TestNewLoopPacket.fresh_concentrations())

    def test_loop_packet_records_what_was_injected(self):
        p = self.make_purple()
        p.new_loop_packet(types.SimpleNamespace(packet={'dateTime': 1000.0}))
        for obs in user.purple.PM_OBS:
            self.assertEqual(p.injections[obs], [1000.0])

    def test_only_injected_observations_are_recorded(self):
        # No humidity means no pm2_5 (and no AQI), but pm1_0 and pm10_0 go in.
        p = TestNewLoopPacket.make_purple(
            TestNewLoopPacket.fresh_concentrations(current_humidity=None))
        p.new_loop_packet(types.SimpleNamespace(packet={'dateTime': 1000.0}))
        self.assertEqual(p.injections['pm1_0'], [1000.0])
        self.assertEqual(p.injections['pm10_0'], [1000.0])
        self.assertEqual(p.injections['pm2_5'], [])

    def test_stale_concentrations_record_nothing(self):
        p = TestNewLoopPacket.make_purple(
            TestNewLoopPacket.fresh_concentrations(timestamp=time.time() - 121))
        p.new_loop_packet(types.SimpleNamespace(packet={'dateTime': 1000.0}))
        self.assertEqual(p.injections['pm2_5'], [])

    def test_old_injections_pruned(self):
        p = self.make_purple()
        p.new_loop_packet(types.SimpleNamespace(packet={'dateTime': 1000.0}))
        # 601 seconds later: outside the two-archive-interval retention.
        p.new_loop_packet(types.SimpleNamespace(packet={'dateTime': 1601.0}))
        self.assertEqual(p.injections['pm2_5'], [1601.0])

    def test_injected_in_window_is_start_exclusive_end_inclusive(self):
        # The WeeWX archive period is (dateTime - interval, dateTime].
        p = self.make_purple()
        p.injections['pm2_5'] = [1000.0]
        self.assertTrue(p.injected_in('pm2_5', 700.0, 1000.0))
        self.assertFalse(p.injected_in('pm2_5', 1000.0, 1300.0))
        self.assertFalse(p.injected_in('pm2_5', 400.0, 700.0))

class TestFetchProxyArchiveRecords(unittest.TestCase):

    def setUp(self):
        self.source = make_source('Proxy1', is_proxy=True, hostname='proxy', port=8000, timeout=7)

    def test_url_carries_the_weewx_period(self):
        # purple-proxy's since_ts is exclusive and max_ts inclusive -- exactly
        # a WeeWX archive period, so no off-by-one adjustment is needed.
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse([])) as get:
            records = user.purple.fetch_proxy_archive_records(self.source, 1000, 1300)
        self.assertEqual(records, [])
        _, kwargs = get.call_args
        self.assertEqual(
            kwargs['url'],
            'http://proxy:8000/fetch-archive-records?since_ts=1000,max_ts=1300')
        self.assertEqual(kwargs['timeout'], 7)   # the source's configured timeout

    def test_records_are_populated(self):
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse([VALID_PKT])):
            records = user.purple.fetch_proxy_archive_records(self.source, 1000, 1300)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['pm2_5_cf_1'], 5.00)
        self.assertEqual(records[0]['pm2_5_cf_1_b'], 5.00)

    def test_insane_records_dropped_sane_ones_kept(self):
        insane = dict(VALID_PKT)
        del insane['pm2_5_cf_1']
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse([insane, VALID_PKT])):
            records = user.purple.fetch_proxy_archive_records(self.source, 1000, 1300)
        self.assertEqual(len(records), 1)

    def test_unreachable_proxy_returns_none(self):
        # None (could not ask) is not the same as [] (asked, nothing there).
        with mock.patch('user.purple.requests.get',
                        side_effect=Exception('connection refused')):
            self.assertIsNone(
                user.purple.fetch_proxy_archive_records(self.source, 1000, 1300))

    def test_non_dict_element_returns_none(self):
        # A port pointed at some other service can return well-formed json
        # that is nothing like a list of readings.  This runs on the main
        # thread: anything that escapes takes weewxd down.
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse([1, 2, 3])):
            self.assertIsNone(
                user.purple.fetch_proxy_archive_records(self.source, 1000, 1300))

    def test_non_list_response_returns_none(self):
        with mock.patch('user.purple.requests.get',
                        return_value=FakeResponse({'error': 'bad request'})):
            self.assertIsNone(
                user.purple.fetch_proxy_archive_records(self.source, 1000, 1300))

    def test_terminate_passes_through(self):
        # A main-thread path: weewxd's shutdown must not be swallowed.
        with weewxd_running(), \
             mock.patch('user.purple.requests.get', side_effect=Terminate('shutdown')):
            with self.assertRaises(Terminate):
                user.purple.fetch_proxy_archive_records(self.source, 1000, 1300)

class TestAveragePmValues(unittest.TestCase):

    def test_corrected_values_are_averaged(self):
        # Correct each record, then average -- not the other way around.
        hazy = dict(VALID_PKT)
        for key in ['pm2_5_cf_1', 'pm2_5_cf_1_b', 'pm2_5_atm', 'pm2_5_atm_b']:
            hazy[key] = 40.00
        records = [user.purple.populate_record(1000, VALID_PKT),
                   user.purple.populate_record(1300, hazy)]
        values = user.purple.average_pm_values(records)
        expected = (AQI.compute_pm2_5_us_epa_correction(5.0, 5.0, 35, 69)
                    + AQI.compute_pm2_5_us_epa_correction(40.0, 40.0, 35, 69)) / 2.0
        self.assertAlmostEqual(values['pm2_5'], expected)
        # pm1_0 and pm10_0 are the atm values, averaged across the channels.
        self.assertAlmostEqual(values['pm1_0'], 3.0)
        self.assertAlmostEqual(values['pm10_0'], 5.5)

    def test_partial_b_channel_record_does_not_raise(self):
        # is_sane gates its b-channel checks on 'pm2.5_aqi_b', so a record can
        # carry one _b field and not another and still be judged sane.  This
        # runs on the main thread: a KeyError here would stop weewxd.
        partial = dict(VALID_PKT)
        for key in ['pm2_5_cf_1_b', 'pm10_0_atm_b', 'pm2.5_aqi_b']:
            del partial[key]
        values = user.purple.average_pm_values(
            [user.purple.populate_record(1000, partial)])
        # The a/b average is taken only where both channels are present.
        self.assertAlmostEqual(values['pm1_0'], 3.0)
        self.assertAlmostEqual(values['pm10_0'], 5.0)
        self.assertAlmostEqual(
            values['pm2_5'], AQI.compute_pm2_5_us_epa_correction(5.0, 5.0, 35, 69))

    def test_single_sensor_records(self):
        records = [user.purple.populate_record(1000, a_only_pkt())]
        values = user.purple.average_pm_values(records)
        self.assertAlmostEqual(
            values['pm2_5'], AQI.compute_pm2_5_us_epa_correction(5.0, 5.0, 35, 69))
        self.assertAlmostEqual(values['pm10_0'], 5.0)

class TestNewArchiveRecord(unittest.TestCase):
    """Backfilling the periods this extension never saw.  The proxy fetch is
    mocked throughout: what is under test is the decision to fetch, and what
    is done with the answer."""

    def setUp(self):
        self.proxy = make_source('Proxy1', is_proxy=True, hostname='proxy', port=8000)
        self.p = TestNewLoopPacket.make_purple(
            TestNewLoopPacket.fresh_concentrations(), sources=[self.proxy])
        self.proxy_records = [user.purple.populate_record(1000, VALID_PKT)]
        self.expected = user.purple.average_pm_values(self.proxy_records)

    def make_record(self, end_ts, interval=5, **fields):
        record = {'dateTime': end_ts, 'usUnits': weewx.US, 'interval': interval}
        record.update(fields)
        return record

    def fire(self, record, fetched=None):
        with mock.patch('user.purple.fetch_proxy_archive_records',
                        return_value=fetched) as fetch:
            self.p.new_archive_record(types.SimpleNamespace(record=record))
        return fetch

    def test_period_we_injected_into_is_left_alone(self):
        end_ts = int(time.time())
        # One loop packet's worth of pm inside the period is enough: the
        # accumulator has samples, and under hardware record generation it
        # grafts them on after this handler runs.
        for obs in user.purple.PM_OBS:
            self.p.injections[obs] = [end_ts - 10]
        record = self.make_record(end_ts)
        fetch = self.fire(record, self.proxy_records)
        fetch.assert_not_called()
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_period_we_missed_is_filled_from_proxy_archive(self):
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        fetch = self.fire(record, self.proxy_records)
        args, _ = fetch.call_args
        self.assertEqual(args[1], end_ts - 300)   # since_ts: period start
        self.assertEqual(args[2], end_ts)         # max_ts:   period end
        for obs in user.purple.PM_OBS:
            self.assertAlmostEqual(record[obs], self.expected[obs])

    def test_present_but_none_is_filled(self):
        # Software record generation: the accumulator has already had its say
        # and wrote None for a type it holds with no usable values.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts, pm1_0=None, pm2_5=None, pm10_0=None)
        self.fire(record, self.proxy_records)
        for obs in user.purple.PM_OBS:
            self.assertAlmostEqual(record[obs], self.expected[obs])

    def test_values_the_accumulator_supplied_are_not_overwritten(self):
        # Software record generation, a period with samples in it.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts, pm1_0=1.0, pm2_5=2.0, pm10_0=3.0)
        fetch = self.fire(record, self.proxy_records)
        fetch.assert_not_called()
        self.assertEqual((record['pm1_0'], record['pm2_5'], record['pm10_0']),
                         (1.0, 2.0, 3.0))

    def test_backfill_is_per_observation(self):
        end_ts = int(time.time()) - 86400
        self.p.injections['pm1_0'] = [end_ts - 10]
        record = self.make_record(end_ts)
        self.fire(record, self.proxy_records)
        self.assertNotIn('pm1_0', record)
        self.assertAlmostEqual(record['pm2_5'], self.expected['pm2_5'])
        self.assertAlmostEqual(record['pm10_0'], self.expected['pm10_0'])

    def test_records_own_interval_sets_the_window(self):
        # A logger's catchup records need not be on archive boundaries.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts, interval=17)
        fetch = self.fire(record, self.proxy_records)
        args, _ = fetch.call_args
        self.assertEqual(args[1], end_ts - 17 * 60)

    def test_missing_interval_falls_back_to_archive_interval(self):
        end_ts = int(time.time()) - 86400
        record = {'dateTime': end_ts, 'usUnits': weewx.US}
        fetch = self.fire(record, self.proxy_records)
        args, _ = fetch.call_args
        self.assertEqual(args[1], end_ts - 300)

    def test_a_null_interval_does_not_take_weewxd_down(self):
        # A record read back out of a database can carry interval as NULL,
        # which a default for an absent key never sees.  This runs on the main
        # thread ahead of the guarded fetch, so a TypeError here would stop
        # weewxd.  Fall back to the archive interval instead.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts, interval=None)
        fetch = self.fire(record, self.proxy_records)
        args, _ = fetch.call_args
        self.assertEqual(args[1], end_ts - 300)
        for obs in user.purple.PM_OBS:
            self.assertAlmostEqual(record[obs], self.expected[obs])

    def test_a_fractional_interval_is_not_truncated(self):
        # Under software record generation WeeWX sets interval to
        # archive_interval / 60, so an archive interval that is not a whole
        # number of minutes arrives fractional: 90 seconds as 1.5.
        end_ts = int(time.time()) - 86400
        self.p.archive_interval = 90
        record = self.make_record(end_ts, interval=1.5)
        fetch = self.fire(record, self.proxy_records)
        args, _ = fetch.call_args
        self.assertEqual(args[1], end_ts - 90)

    def test_a_reading_inside_a_fractional_period_counts_as_seen(self):
        # Truncating 1.5 to one minute would put the window's start 30
        # seconds inside the period, and this injection would fall outside
        # it -- so we would backfill a period we contributed to.
        end_ts = int(time.time()) - 86400
        self.p.archive_interval = 90
        for obs in user.purple.PM_OBS:
            self.p.injections[obs] = [end_ts - 80]
        record = self.make_record(end_ts, interval=1.5)
        fetch = self.fire(record, self.proxy_records)
        fetch.assert_not_called()
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_just_closed_period_falls_back_to_current_reading(self):
        # The proxy writes a period's record on its first poll at or past the
        # boundary -- usually after WeeWX has archived the period.
        end_ts = int(time.time())
        record = self.make_record(end_ts)
        self.fire(record, [])
        conc = self.p.cfg.concentrations
        self.assertAlmostEqual(record['pm2_5'], user.purple.compute_pm_values(conc)['pm2_5'])

    def test_period_older_than_the_two_minute_average_is_left_alone(self):
        # A startup catchup after a correlated outage: WeeWX and the proxies
        # were down together, so no proxy holds the period.  A reading of the
        # last two minutes says nothing about a period that closed before that
        # span began -- leave the columns empty.
        end_ts = int(time.time()) - 121
        record = self.make_record(end_ts)
        self.fire(record, [])
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_period_within_the_two_minute_average_is_filled(self):
        # Down across a boundary and back a minute later: the two minute
        # average still overlaps the period, so it stands in nicely.
        end_ts = int(time.time()) - 60
        record = self.make_record(end_ts)
        self.fire(record, [])
        conc = self.p.cfg.concentrations
        self.assertAlmostEqual(record['pm2_5'], user.purple.compute_pm_values(conc)['pm2_5'])

    def test_old_period_does_not_fall_back_to_current_reading(self):
        # A current reading says nothing about a period hours ago.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        self.fire(record, [])
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_stale_concentrations_are_not_used_for_the_fallback(self):
        end_ts = int(time.time())
        with self.p.cfg.lock:
            self.p.cfg.concentrations = TestNewLoopPacket.fresh_concentrations(
                timestamp=time.time() - 121)
        record = self.make_record(end_ts)
        self.fire(record, [])
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_unreachable_proxy_leaves_the_record_alone(self):
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        self.fire(record, None)
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_second_proxy_consulted_when_the_first_has_nothing(self):
        proxy2 = make_source('Proxy2', is_proxy=True, hostname='proxy2', port=8000)
        sensor = make_source('Sensor1', is_proxy=False, hostname='sensor')
        self.p.cfg = make_cfg(sources=[self.proxy, proxy2, sensor],
                              concentrations=self.p.cfg.concentrations)
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        with mock.patch('user.purple.fetch_proxy_archive_records',
                        side_effect=[None, self.proxy_records]) as fetch:
            self.p.new_archive_record(types.SimpleNamespace(record=record))
        # Both proxies asked, in configured order; the sensor never is.
        self.assertEqual([call.args[0].hostname for call in fetch.call_args_list],
                         ['proxy', 'proxy2'])
        self.assertAlmostEqual(record['pm2_5'], self.expected['pm2_5'])

    def test_unreachable_proxy_is_not_asked_again_this_period(self):
        # A startup catchup hands over its records back to back; waiting out
        # the timeout for each of them adds up, and buys nothing.
        end_ts = int(time.time()) - 86400
        with mock.patch('user.purple.fetch_proxy_archive_records',
                        return_value=None) as fetch:
            for n in range(5):
                self.p.new_archive_record(types.SimpleNamespace(
                    record=self.make_record(end_ts + n * 300)))
        fetch.assert_called_once()

    def test_unreachable_proxy_is_asked_again_after_an_archive_interval(self):
        end_ts = int(time.time()) - 86400
        with mock.patch('user.purple.fetch_proxy_archive_records',
                        return_value=None) as fetch:
            self.p.new_archive_record(types.SimpleNamespace(record=self.make_record(end_ts)))
            # Pretend the cooldown has expired.
            self.p.proxy_retry_after = {key: 0.0 for key in self.p.proxy_retry_after}
            self.p.new_archive_record(types.SimpleNamespace(record=self.make_record(end_ts + 300)))
        self.assertEqual(fetch.call_count, 2)

    def test_reachable_proxy_with_nothing_is_asked_again(self):
        # An empty answer is not a failure: for the period that just closed
        # the proxy simply has not written its record yet.
        end_ts = int(time.time()) - 86400
        with mock.patch('user.purple.fetch_proxy_archive_records',
                        return_value=[]) as fetch:
            self.p.new_archive_record(types.SimpleNamespace(record=self.make_record(end_ts)))
            self.p.new_archive_record(types.SimpleNamespace(record=self.make_record(end_ts + 300)))
        self.assertEqual(fetch.call_count, 2)

    def test_a_failing_backfill_never_escapes(self):
        # Main thread: an exception here would go up through dispatchEvent and
        # stop weewxd.  The record is left as it arrived.
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        with mock.patch.object(self.p, 'backfill_values',
                               side_effect=KeyError('pm2_5_cf_1_b')):
            self.p.new_archive_record(types.SimpleNamespace(record=record))
        for obs in user.purple.PM_OBS:
            self.assertNotIn(obs, record)

    def test_terminate_is_not_swallowed_by_that_guard(self):
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        with weewxd_running(), \
             mock.patch.object(self.p, 'backfill_values',
                               side_effect=Terminate('shutdown')):
            with self.assertRaises(Terminate):
                self.p.new_archive_record(types.SimpleNamespace(record=record))

    def test_disabled_proxy_is_not_asked(self):
        disabled = make_source('Proxy1', is_proxy=True, enable=False, hostname='proxy')
        self.p.cfg = make_cfg(sources=[disabled],
                              concentrations=self.p.cfg.concentrations)
        end_ts = int(time.time()) - 86400
        record = self.make_record(end_ts)
        fetch = self.fire(record, self.proxy_records)
        fetch.assert_not_called()

class StopPolling(BaseException):
    """Ends a poller's loop from outside.  A BaseException, so the loop's own
    `except Exception` cannot swallow it."""

class StopAt:
    """Stands in for the Event a poller waits on: records every wait, without
    waiting, and answers the nth as though the service had been shut down.

    is_set() stays False, so only the wait's answer can end the loop, and a
    poller that goes on to wait again is stopped by StopPolling: the test
    fails instead of hanging."""
    def __init__(self, n):
        self.n = n
        self.waits = []

    def is_set(self):
        return False

    def wait(self, secs):
        self.waits.append(secs)
        if len(self.waits) > self.n:
            raise StopPolling('waited again after being told to stop')
        return len(self.waits) == self.n

def no_sleeping(secs):
    """In place of time.sleep: a poller pausing there cannot be stopped."""
    raise StopPolling('time.sleep(%s) in a poller' % secs)

class TestPollerStops(unittest.TestCase):
    """After a recoverable error weewxd shuts the engine down and builds a new
    one in the same process.  The old poller used to run on beside the new,
    one more for every restart."""

    CONFIG: Dict[str, Any] = {
        'Purple': {'Sensor1': {'enable': True, 'hostname': 'sensor1'}},
        'StdArchive': {'archive_interval': 300},
    }

    def setUp(self):
        xtypes = list(weewx.xtypes.xtypes)
        accum_maps = list(weewx.accum.accum_dict.maps)
        def restore():
            weewx.xtypes.xtypes[:] = xtypes
            weewx.accum.accum_dict.maps[:] = accum_maps
        self.addCleanup(restore)

    @staticmethod
    def make_engine():
        engine = mock.Mock()
        engine.console.archive_interval = 300
        return engine

    def test_stops_at_the_wait_between_polls(self):
        def explode(cfg):
            raise RuntimeError('boom')
        for name, get in (('a good poll', lambda cfg: None), ('a poll that raises', explode)):
            for n in (1, 2):
                with self.subTest(after=name, n=n), \
                        mock.patch('user.purple.get_concentrations', side_effect=get) as polled, \
                        mock.patch.object(user.purple.time, 'sleep', no_sleeping):
                    stop = StopAt(n)
                    user.purple.DevicePoller(make_cfg(poll_secs=15), stop).poll_device()
                    self.assertEqual(stop.waits, [15] * n)
                    self.assertEqual(polled.call_count, n)

    def test_a_stop_during_a_poll_is_the_last_poll(self):
        """A real Event, set while the request is out."""
        stop = threading.Event()
        polls = []
        def get(cfg):
            polls.append(cfg)
            if len(polls) > 1:
                raise StopPolling('polled again after the stop')
            stop.set()
        with mock.patch('user.purple.get_concentrations', get), \
                mock.patch.object(user.purple.time, 'sleep', no_sleeping):
            user.purple.DevicePoller(make_cfg(), stop).poll_device()
        self.assertEqual(len(polls), 1)

    def test_engine_restarts_leave_no_poller(self):
        """Real threads, three engines over, told apart by what was running
        before.  shutDown is called directly: the engine swallows what it
        raises."""
        with mock.patch('user.purple.get_concentrations', return_value=None):
            for _ in range(3):
                before = set(threading.enumerate())
                service = Purple(self.make_engine(), self.CONFIG)
                pollers = set(threading.enumerate()) - before
                self.assertEqual(len(pollers), 1)
                service.shutDown()
                for t in pollers:
                    t.join(5)
                self.assertEqual([t.name for t in pollers if t.is_alive()], [])

    def test_shutdown_with_no_sources(self):
        """No source configured, so no poller was ever started."""
        service = Purple(self.make_engine(), {'Purple': {}, 'StdArchive': {'archive_interval': 300}})
        service.shutDown()

class TestPurpleInit(unittest.TestCase):
    """Startup wiring: config parsing, xtype registration, poller launch.
    The engine is a mock and both the initial fetch and the poller thread
    are patched out, so nothing touches the network."""

    def test_startup_with_sources(self):
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {
            'Purple': {
                'poll_secs': 50,
                'Sensor1': {'enable': True, 'hostname': 'sensor1'},
                'Sensor2': {'enable': False, 'hostname': 'sensor2'},
            },
        }
        conc = TestNewLoopPacket.fresh_concentrations()
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=conc) as gc, \
                 mock.patch('user.purple.threading.Thread') as thread_cls:
                p = Purple(engine, config)
            # The synchronous startup fetch ran and its result is stored.
            gc.assert_called_once()
            self.assertIs(p.cfg.concentrations, conc)
            self.assertEqual(p.cfg.poll_secs, 50)
            self.assertEqual(p.cfg.fresh_secs, 150)   # max(120, 3 * 50)
            self.assertEqual(len(p.cfg.sources), 2)   # disabled sources still parsed
            # The AQI xtype is registered at the front of the list.
            self.assertEqual(len(weewx.xtypes.xtypes), n_xtypes + 1)
            self.assertIsInstance(weewx.xtypes.xtypes[0], AQI)
            # The noop accumulator extractors are registered, so the archive
            # record can't shadow the xtype.
            self.assertEqual(
                weewx.accum.accum_dict['pm2_5_aqi'], {'extractor': 'noop'})
            # The poller thread was created as a daemon and started.
            _, kwargs = thread_cls.call_args
            self.assertTrue(kwargs['daemon'])
            self.assertEqual(kwargs['name'], 'Purple')
            thread_cls.return_value.start.assert_called_once()
            # Bound to NEW_LOOP_PACKET.
            engine.bind.assert_called_once_with(weewx.NEW_LOOP_PACKET, p.new_loop_packet)
        finally:
            # Unregister anything this test added to the global xtypes list
            # and the global accumulator config.
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_a_second_engine_registers_nothing_more(self):
        """After some errors weewxd builds a new engine, and so a new Purple,
        in the same process.  The xtype list and the accumulator config are
        module globals that outlive the engine, so the second Purple must
        add neither another AQI nor another extractor map."""
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {'Purple': {'Sensor1': {'enable': True, 'hostname': 'sensor1'}}}
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                Purple(engine, config)
                n_maps = len(weewx.accum.accum_dict.maps)
                Purple(engine, config)
            self.assertEqual(
                sum(isinstance(xtype, AQI) for xtype in weewx.xtypes.xtypes), 1)
            self.assertEqual(len(weewx.xtypes.xtypes), n_xtypes + 1)
            self.assertEqual(len(weewx.accum.accum_dict.maps), n_maps)
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_startup_without_sources_is_inoperable(self):
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {'Purple': {'Sensor1': {'enable': False, 'hostname': 's'}}}
        n_xtypes = len(weewx.xtypes.xtypes)
        with mock.patch('user.purple.get_concentrations') as gc, \
             mock.patch('user.purple.threading.Thread') as thread_cls:
            p = Purple(engine, config)
        # No fetch, no xtype, no poller, no binding -- but no crash either.
        gc.assert_not_called()
        thread_cls.assert_not_called()
        engine.bind.assert_not_called()
        self.assertEqual(len(weewx.xtypes.xtypes), n_xtypes)
        # Defaults were still parsed.
        self.assertEqual(p.cfg.poll_secs, 15)
        self.assertEqual(p.cfg.fresh_secs, 120)

    def test_no_archive_binding_without_a_proxy(self):
        # A direct sensor keeps no history, so there is nothing to backfill
        # from: the handler is not bound at all, and a direct-sensor install
        # sees nothing of this in its log.
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {'Purple': {'Sensor1': {'enable': True, 'hostname': 'sensor1'}}}
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                p = Purple(engine, config)
            engine.bind.assert_called_once_with(weewx.NEW_LOOP_PACKET, p.new_loop_packet)
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_archive_binding_with_a_proxy(self):
        engine = mock.Mock()
        # A console that archives every ten minutes, whatever weewx.conf says.
        engine.console.archive_interval = 600
        config = {
            'StdArchive': {'archive_interval': 300},
            'Purple': {
                'Proxy1': {'enable': True, 'hostname': 'proxy1'},
                'Sensor1': {'enable': True, 'hostname': 'sensor1'},
            },
        }
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                p = Purple(engine, config)
            engine.bind.assert_has_calls([
                mock.call(weewx.NEW_LOOP_PACKET, p.new_loop_packet),
                mock.call(weewx.NEW_ARCHIVE_RECORD, p.new_archive_record)])
            # The interval comes from the console, not weewx.conf, and the
            # injection tally is kept for two of them.
            self.assertEqual(p.archive_interval, 600)
            self.assertEqual(p.injection_retention_secs, 1200)
            self.assertEqual(sorted(p.injections), sorted(user.purple.PM_OBS))
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_archive_interval_under_software_generation_ignores_the_console(self):
        # WeeWX consults the console only for hardware record generation
        # (engine.py:544, 566-580); under software generation weewx.conf wins
        # even when the console reports an interval of its own.
        engine = mock.Mock()
        engine.console.archive_interval = 1800
        config = {
            'StdArchive': {'record_generation': 'software', 'archive_interval': 300},
            'Purple': {'Proxy1': {'enable': True, 'hostname': 'proxy1'}},
        }
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                p = Purple(engine, config)
            self.assertEqual(p.archive_interval, 300)
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_archive_interval_of_none_falls_back_to_config(self):
        # A driver that answers None would otherwise stop weewx from starting.
        engine = mock.Mock()
        engine.console.archive_interval = None
        config = {
            'StdArchive': {'archive_interval': 600},
            'Purple': {'Proxy1': {'enable': True, 'hostname': 'proxy1'}},
        }
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                p = Purple(engine, config)
            self.assertEqual(p.archive_interval, 600)
            self.assertEqual(p.injection_retention_secs, 1200)
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_archive_interval_falls_back_to_config(self):
        # A driver that cannot report its interval (engine.py does the same).
        engine = mock.Mock()
        type(engine.console).archive_interval = mock.PropertyMock(
            side_effect=NotImplementedError)
        config = {
            'StdArchive': {'archive_interval': 900},
            'Purple': {'Proxy1': {'enable': True, 'hostname': 'proxy1'}},
        }
        n_xtypes = len(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.purple.get_concentrations', return_value=None), \
                 mock.patch('user.purple.threading.Thread'):
                p = Purple(engine, config)
            self.assertEqual(p.archive_interval, 900)
        finally:
            del weewx.xtypes.xtypes[0:len(weewx.xtypes.xtypes) - n_xtypes]
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

class TestAccumulatorExtractors(unittest.TestCase):
    """The accumulator must not fold the loop-injected AQI fields into
    archive records: WeeWX's default avg extractor would average the
    already-rounded AQI integers (a meaningless quantity), and during
    real-time report generation $current uses the archive record directly,
    shadowing the AQI xtype.  extractor = noop drops the fields so lookups
    fall through to the xtype."""

    def setUp(self):
        self.orig_accum_maps = list(weewx.accum.accum_dict.maps)

    def tearDown(self):
        weewx.accum.accum_dict.maps[:] = self.orig_accum_maps

    def test_noop_extractor_registered_for_aqi_and_color(self):
        AQI.register_accumulator_extractors()
        for obs_type in ['pm2_5_aqi', 'pm2_5_aqi_color']:
            self.assertEqual(
                weewx.accum.accum_dict[obs_type]['extractor'], 'noop')

    def test_aqi_fields_dropped_from_extracted_record(self):
        AQI.register_accumulator_extractors()
        accum = weewx.accum.Accum(
            weeutil.weeutil.TimeSpan(1700000000, 1700000300))
        # Loop packets whose AQI toggles between 0 and 1: the default avg
        # extractor would put a bogus fractional AQI in the record.
        for i, (pm, aqi) in enumerate([(0.05, 0), (0.155, 1), (0.155, 1)]):
            accum.addRecord({
                'dateTime': 1700000100 + 15 * i,
                'usUnits': weewx.US,
                'pm2_5': pm,
                'pm2_5_aqi': aqi,
                'pm2_5_aqi_color': 128 * i,
            })
        record = accum.getRecord()
        # The concentration is extracted (averaged) as before...
        self.assertAlmostEqual(record['pm2_5'], (0.05 + 0.155 + 0.155) / 3)
        # ...but the AQI fields are dropped, leaving $current to the xtype.
        self.assertNotIn('pm2_5_aqi', record)
        self.assertNotIn('pm2_5_aqi_color', record)

    def test_user_accumulator_config_takes_precedence(self):
        AQI.register_accumulator_extractors()
        # weewx.accum.initialize() loads the user's [Accumulator] section in
        # front of everything else; a user override must win over ours.
        weewx.accum.initialize(
            {'Accumulator': {'pm2_5_aqi': {'extractor': 'avg'}}})
        self.assertEqual(
            weewx.accum.accum_dict['pm2_5_aqi']['extractor'], 'avg')
        # Types the user didn't override still get ours.
        self.assertEqual(
            weewx.accum.accum_dict['pm2_5_aqi_color']['extractor'], 'noop')

class TestGetScalar(unittest.TestCase):

    def test_another_type_is_refused_before_any_logging(self):
        """First in the xtype chain, get_scalar sees every scalar lookup on
        the station, so a type it does not serve is refused before anything
        else -- not even a debug message is formatted."""
        with mock.patch('user.purple.log') as log_mock:
            with self.assertRaises(weewx.UnknownType):
                AQI.get_scalar('outTemp', {'dateTime': 1700000000, 'usUnits': weewx.US})
        log_mock.debug.assert_not_called()

    def test_options_are_accepted(self):
        """weewx.xtypes passes every xtype its option_dict.  Without it in
        the signature the call raised TypeError and was retried without
        it."""
        record = {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': 21.8}
        self.assertEqual(AQI.get_scalar('pm2_5_aqi', record, None, week_start=6).value, 75)
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('outTemp', record, None, week_start=6)

    def test_aqi(self):
        record = {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': 21.8}
        vt = AQI.get_scalar('pm2_5_aqi', record)
        self.assertEqual(vt.value, 75)
        self.assertEqual(vt.unit, 'aqi')
        self.assertEqual(vt.group, 'air_quality_index')

    def test_aqi_color(self):
        record = {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': 21.8}
        vt = AQI.get_scalar('pm2_5_aqi_color', record)
        self.assertEqual(vt.value, TestComputeAqiColor.YELLOW)
        self.assertEqual(vt.unit, 'aqi_color')

    def test_unknown_type(self):
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('outTemp', {'pm2_5': 1.0})

    def test_no_record(self):
        with self.assertRaises(weewx.CannotCalculate):
            AQI.get_scalar('pm2_5_aqi', None)

    def test_record_without_pm2_5(self):
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_aqi', {'dateTime': 1700000000, 'usUnits': weewx.US})

    def test_record_with_null_pm2_5(self):
        # Catchup records inserted at startup have pm2_5 of None.
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_aqi',
                           {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': None})

    def test_record_without_usunits(self):
        with self.assertRaises(weewx.CannotCalculate):
            AQI.get_scalar('pm2_5_aqi', {'dateTime': 1700000000, 'pm2_5': 21.8})

class TestGetSeries(unittest.TestCase):

    def test_options_are_accepted_and_passed_on(self):
        """weewx.xtypes passes every xtype its option_dict.  Without it in
        the signature the call raised TypeError and was retried without it,
        for every type, since this xtype is first in the chain.  An
        aggregated series hands the options on to ArchiveTable."""
        span = weeutil.weeutil.TimeSpan(0, 4000)
        with self.assertRaises(weewx.UnknownType):
            AQI.get_series('outTemp', span, None, week_start=6)
        with mock.patch('weewx.xtypes.ArchiveTable.get_series') as archive_series:
            AQI.get_series('pm2_5_aqi', span, 'db', 'avg', 3600, week_start=6)
        # pm2_5_archive_only: an hour is shorter than a day.
        archive_series.assert_called_once_with('pm2_5_aqi', span, 'db', 'avg', 3600,
                                               week_start=6, pm2_5_archive_only=True)

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            "CREATE TABLE archive (dateTime INTEGER PRIMARY KEY, usUnits INTEGER, "
            "`interval` INTEGER, pm2_5 REAL)")
        self.db_manager = FakeDBManager(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_unknown_type(self):
        with self.assertRaises(weewx.UnknownType):
            AQI.get_series('outTemp', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)

    def test_series_without_aggregation(self):
        rows = [(3600, weewx.US, 5, 9.0), (3900, weewx.US, 5, 35.4)]
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)", rows)
        start_vt, stop_vt, data_vt = AQI.get_series(
            'pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)
        self.assertEqual(start_vt.value, [3300, 3600])
        self.assertEqual(stop_vt.value, [3600, 3900])
        self.assertEqual(data_vt.value, [50, 100])
        self.assertEqual(data_vt.unit, 'aqi')
        self.assertEqual(data_vt.group, 'air_quality_index')

    def test_series_of_colors(self):
        self.conn.execute("INSERT INTO archive VALUES (?, ?, ?, ?)",
                          (3600, weewx.US, 5, 55.5))
        _, _, data_vt = AQI.get_series(
            'pm2_5_aqi_color', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)
        self.assertEqual(data_vt.value, [TestComputeAqiColor.RED])

    def test_mixed_unit_systems_rejected(self):
        rows = [(3600, weewx.US, 5, 9.0), (3900, weewx.METRIC, 5, 35.4)]
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)", rows)
        with self.assertRaises(weewx.UnsupportedFeature):
            AQI.get_series('pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)

    def test_aggregation_delegates_to_archive_table(self):
        sentinel = object()
        with mock.patch.object(weewx.xtypes.ArchiveTable, 'get_series',
                               return_value=sentinel) as m:
            result = AQI.get_series('pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000),
                                    self.db_manager, 'avg', 3600)
        self.assertIs(result, sentinel)
        m.assert_called_once()

class TestGetAggregate(unittest.TestCase):
    """Runs the xtype's aggregation SQL against a real (SQLite) database:
    an archive table and a pm2_5 daily summary table."""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            "CREATE TABLE archive (dateTime INTEGER PRIMARY KEY, usUnits INTEGER, "
            "`interval` INTEGER, pm2_5 REAL)")
        self.conn.execute(
            "CREATE TABLE archive_day_pm2_5 (dateTime INTEGER PRIMARY KEY, "
            "min REAL, mintime INTEGER, max REAL, maxtime INTEGER, "
            "sum REAL, count INTEGER, wsum REAL, sumtime INTEGER)")
        self.db_manager = FakeDBManager(self.conn)

    def tearDown(self):
        self.conn.close()

    def insert_archive(self, rows):
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)",
                              [(ts, weewx.US, 5, pm) for ts, pm in rows])

    def test_unknown_type(self):
        with self.assertRaises(weewx.UnknownType):
            AQI.get_aggregate('outTemp', weeutil.weeutil.TimeSpan(1000, 5000),
                              'avg', self.db_manager)

    def test_unknown_aggregation(self):
        for agg in ['sum', 'not_a_thing']:
            with self.assertRaises(weewx.UnknownAggregation):
                AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(1000, 5000),
                                  agg, self.db_manager)

    def test_archive_table_aggregates(self):
        # A span NOT on day boundaries: every aggregate must run against
        # the archive table.  (Before v5.0 the first/last SQL was
        # syntactically invalid; this test executes every statement.)
        self.insert_archive([(2000, 9.0), (3000, 35.4), (4000, 55.4)])
        span = weeutil.weeutil.TimeSpan(1000, 5000)
        expectations = {
            'first': 50,   # pm2_5 9.0
            'last': 150,   # pm2_5 55.4
            'min': 50,
            'max': 150,
            'avg': 96,     # pm2_5 (9.0 + 35.4 + 55.4) / 3 = 33.26
        }
        for agg, expected in expectations.items():
            vt = AQI.get_aggregate('pm2_5_aqi', span, agg, self.db_manager)
            self.assertEqual(vt.value, expected, 'aggregate %s' % agg)
            self.assertEqual(vt.unit, 'aqi')

    def test_a_leading_null_does_not_hide_the_days_aggregates(self):
        """A NULL pm2_5 at the START of the span -- what an outage across
        midnight leaves behind, the catchup records WeeWX archives on restart
        for periods no proxy could fill -- stops none of the aggregates the
        sample report's tiles read.

        It does stop `$day.pm2_5_aqi.has_data`, and that is why the page
        gates on `$day.pm2_5.has_data` instead (pinned by
        TestSkinCategoryTable).  has_data resolves through the 'not_null'
        aggregate, which this xtype does not implement; WeeWX falls through
        to XTypeTable, whose record walk catches only CannotCalculate, while
        get_scalar raises UnknownType on a NULL pm2_5.  A leading NULL kills
        the walk before it reaches a good record; a NULL later in the day is
        harmless, because the walk has already returned True.  The second
        half of this test pins that raise -- if WeeWX or this xtype ever
        makes the walk survive a NULL, this test still passes and the gate
        simply stops mattering."""
        self.insert_archive([(2000, None), (3000, 9.0), (4000, 55.4)])
        span = weeutil.weeutil.TimeSpan(1000, 5000)
        for agg, expected in (('max', 150), ('min', 50), ('avg', 94),
                              ('first', 50), ('last', 150), ('count', 2)):
            vt = AQI.get_aggregate('pm2_5_aqi', span, agg, self.db_manager)
            self.assertEqual(vt.value, expected, 'aggregate %s' % agg)
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_aqi',
                           {'dateTime': 2000, 'usUnits': weewx.US, 'pm2_5': None})

    def test_count_is_not_aqi_transformed(self):
        # Regression: count used to be run through the AQI computation.
        self.insert_archive([(2000, 9.0), (3000, 35.4), (4000, 55.4)])
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(1000, 5000),
                               'count', self.db_manager)
        self.assertEqual(vt.value, 3)

    def test_color_aggregate(self):
        self.insert_archive([(2000, 9.0), (3000, 55.4)])
        vt = AQI.get_aggregate('pm2_5_aqi_color', weeutil.weeutil.TimeSpan(1000, 5000),
                               'max', self.db_manager)
        self.assertEqual(vt.value, TestComputeAqiColor.ORANGE)

    def test_empty_span(self):
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(6000, 7000),
                               'min', self.db_manager)
        self.assertIsNone(vt.value)

    @staticmethod
    def local_midnight(year, month, day):
        return int(time.mktime(
            datetime.datetime(year, month, day).timetuple()))

    def populate_day_summaries(self, with_archive=True):
        day1 = self.local_midnight(2026, 1, 5)
        day2 = self.local_midnight(2026, 1, 6)
        day3 = self.local_midnight(2026, 1, 7)
        # day1: avg 10, min 5, max 25.  day2: avg 30, min 15, max 35.
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day1, 5.0, day1 + 60, 25.0, day1 + 120, 1000.0, 100, 1000.0, 100))
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day2, 15.0, day2 + 60, 35.0, day2 + 120, 3000.0, 100, 3000.0, 100))
        if with_archive:
            # The day-boundary path reads usUnits from the archive table.
            self.insert_archive([(day1 + 300, 10.0)])
        return day1, day3

    def test_day_boundary_fast_path(self):
        day1, day3 = self.populate_day_summaries()
        span = weeutil.weeutil.TimeSpan(day1, day3)
        # Overall: avg (1000+3000)/(100+100) = 20, min 5, max 35.
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'avg', self.db_manager).value,
            AQI.compute_pm2_5_aqi(20.0))
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'min', self.db_manager).value,
            AQI.compute_pm2_5_aqi(5.0))
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'max', self.db_manager).value,
            AQI.compute_pm2_5_aqi(35.0))

    def test_day_boundary_min_and_max_skip_a_day_with_no_readings(self):
        """A day whose records all have a NULL pm2_5 -- a catch-up day nothing
        could fill -- leaves a summary row with min and max NULL.  The span's
        min and max are still those of the days that have readings, for the
        AQI and for its color.  (Taken as `ORDER BY min ASC LIMIT 1`, the
        NULL sorted first and the min came back None.)"""
        day1 = self.local_midnight(2026, 1, 5)
        day2 = self.local_midnight(2026, 1, 6)
        day3 = self.local_midnight(2026, 1, 7)
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day1, 5.0, day1 + 60, 25.0, day1 + 120, 1000.0, 100, 1000.0, 100))
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day2, None, None, None, None, 0.0, 0, 0.0, 0))
        self.insert_archive([(day1 + 300, 10.0)])
        span = weeutil.weeutil.TimeSpan(day1, day3)
        for obs_type, value in (('pm2_5_aqi', AQI.compute_pm2_5_aqi),
                                ('pm2_5_aqi_color',
                                 lambda pm: AQI.compute_pm2_5_aqi_color(AQI.compute_pm2_5_aqi(pm)))):
            for agg, pm in (('min', 5.0), ('max', 25.0)):
                with self.subTest(obs_type=obs_type, aggregate=agg):
                    self.assertEqual(
                        AQI.get_aggregate(obs_type, span, agg, self.db_manager).value,
                        value(pm))

    def test_day_boundary_with_empty_archive_table(self):
        # Day summaries but no archive rows: the usUnits lookup finds no
        # row.  The value still computes; the unit system is unknown.
        day1, day3 = self.populate_day_summaries(with_archive=False)
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(day1, day3),
                               'avg', self.db_manager)
        self.assertEqual(vt.value, AQI.compute_pm2_5_aqi(20.0))
        self.assertIsNone(vt.unit)

    def test_trailing_24h_window_uses_archive_table(self):
        # Regression: a span whose length is a multiple of 24 hours but
        # which does NOT start at midnight used to be routed to the daily
        # summary table, silently including data outside the span.
        day1, _ = self.populate_day_summaries()
        start = day1 + 3600
        stop = start + 24 * 3600
        self.insert_archive([(start + 300, 9.0), (start + 600, 35.4)])
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(start, stop),
                               'avg', self.db_manager)
        # Average of the archive rows within the span, (9.0 + 35.4) / 2 = 22.2;
        # the daily summaries (which would give 10.0) must not be consulted.
        self.assertEqual(vt.value, AQI.compute_pm2_5_aqi(22.2))


class TestAggregateAgreesWithPm2_5(unittest.TestCase):
    """The AQI's min, max and avg are those of the pm2_5 WeeWX reports for the
    same span.  Runs on WeeWX's own manager and its own pm2_5 aggregation, so
    the two cannot drift: three days of records from 19:00 on the first to
    15:00 on the last, with each day's summary holding a loop low and high
    that no archive record reaches."""

    SCHEMA = {
        'table': [('dateTime', 'INTEGER NOT NULL UNIQUE PRIMARY KEY'),
                  ('usUnits', 'INTEGER NOT NULL'),
                  ('interval', 'INTEGER NOT NULL'),
                  ('pm2_5', 'REAL')],
        'day_summaries': [('pm2_5', 'SCALAR')],
    }

    def setUp(self):
        def at(day, hour):
            return int(time.mktime((2026, 1, day, hour, 0, 0, 0, 0, -1)))
        self.at = at
        self.first, self.last = at(5, 19), at(7, 15)
        self.manager = weewx.manager.DaySummaryManager.open_with_create(
            {'database_name': ':memory:', 'driver': 'weedb.sqlite'},
            schema=self.SCHEMA)
        self.addCleanup(self.manager.close)
        self.manager.addRecord([
            {'dateTime': ts, 'usUnits': weewx.US, 'interval': 60, 'pm2_5': pm}
            for ts, pm in ((self.first, 20.0), (at(5, 22), 30.0),
                           (at(6, 12), 40.0), (self.last, 24.0))])
        # The extremes are on the first day, whose summary row is stamped
        # before the span starts, and on the last, which has not ended.
        for day, low, high, wsum in ((5, 12.0, 700.0, 100000.0),
                                     (6, 14.0, 90.0, 150000.0),
                                     (7, 3.0, 60.0, 90000.0)):
            self.manager.getSql(
                'UPDATE archive_day_pm2_5 SET min=?, max=?, wsum=? WHERE dateTime=?',
                (low, high, wsum, at(day, 0)))

    def assert_agrees(self, start, stop):
        """The values agree with WeeWX's pm2_5; returns them by aggregate."""
        span = weeutil.weeutil.TimeSpan(start, stop)
        found = {}
        for agg in ('min', 'max', 'avg'):
            pm = weewx.xtypes.get_aggregate('pm2_5', span, agg, self.manager).value
            aqi = AQI.compute_pm2_5_aqi(pm)
            for obs_type, expected in (('pm2_5_aqi', aqi),
                                       ('pm2_5_aqi_color', AQI.compute_pm2_5_aqi_color(aqi))):
                with self.subTest(obs_type=obs_type, aggregate=agg):
                    self.assertEqual(
                        AQI.get_aggregate(obs_type, span, agg, self.manager).value, expected)
            found[agg] = pm
        return found

    def test_all_time(self):
        """$alltime: first archive record to last, neither at midnight."""
        found = self.assert_agrees(self.first, self.last)
        self.assertEqual((found['min'], found['max']), (3.0, 700.0))

    def test_one_end_of_the_database_and_a_midnight(self):
        self.assertEqual(self.assert_agrees(self.first, self.at(7, 0))['max'], 700.0)
        self.assertEqual(self.assert_agrees(self.at(6, 0), self.last)['min'], 3.0)

    def test_other_spans_use_the_archive_table(self):
        """One end at the database's end does not make up for the other being
        mid-day, and a window inside the data uses neither."""
        for start, stop, high in ((self.at(5, 20), self.last, 40.0),
                                  (self.first, self.at(6, 13), 40.0),
                                  (self.at(5, 20), self.at(6, 20), 40.0)):
            with self.subTest(start=start, stop=stop):
                self.assertEqual(self.assert_agrees(start, stop)['max'], high)

    def test_points_shorter_than_a_day_use_the_archive_table(self):
        """A graph's hourly point can run from midnight to the last record, or
        from the first record to midnight.  Neither may take the day's
        summary: its peak would show as a spike no archive record supports.
        Daily points do take it, the first and last days' included, though
        the last is cut short at the last record."""
        at = self.at
        self.manager.addRecord([
            {'dateTime': ts, 'usUnits': weewx.US, 'interval': 60, 'pm2_5': pm}
            for ts, pm in ((at(8, 0), 21.0), (at(8, 1), 22.0))])
        self.manager.getSql('UPDATE archive_day_pm2_5 SET max=600 WHERE dateTime=?', (at(8, 0),))

        def series(start, stop, interval):
            return AQI.get_series('pm2_5_aqi', weeutil.weeutil.TimeSpan(start, stop),
                                  self.manager, 'max', interval)[2].value

        aqi = AQI.compute_pm2_5_aqi
        # get_series reaches this xtype only through weewx.xtypes' own chain.
        with mock.patch.object(weewx.xtypes, 'xtypes', [AQI()] + weewx.xtypes.xtypes):
            for interval in (3600, '1h', 'hour'):
                with self.subTest('ends at the last record', interval=interval):
                    self.assertEqual(series(at(7, 23), at(8, 1), interval), [aqi(21.0), aqi(22.0)])
            with self.subTest('starts at the first record'):
                self.assertEqual(series(self.first, at(6, 0), 5 * 3600), [aqi(30.0)])
            with self.subTest('daily'):
                self.assertEqual(series(at(5, 0), at(8, 1), 86400),
                                 [aqi(700.0), aqi(90.0), aqi(60.0), aqi(600.0)])

    def test_no_daily_summary_for_pm2_5(self):
        """A database without a pm2_5 summary -- a plain Manager, or a pm2_5
        column added with no summary behind it -- is read from the archive
        table, all-time and whole days alike."""
        self.manager.getSql('DROP TABLE archive_day_pm2_5')
        for daykeys in (set(), None):
            self.manager.daykeys = daykeys
            for start, stop in ((self.first, self.last), (self.at(5, 0), self.at(8, 0))):
                with self.subTest(daykeys=daykeys, start=start):
                    self.assertEqual(
                        AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(start, stop),
                                          'max', self.manager).value,
                        AQI.compute_pm2_5_aqi(40.0))


class TestInstallerConfig(unittest.TestCase):
    """install.py's [StdReport] and [Purple] defaults.  These are only ever
    read on a fresh `weectl extension install`, so a wrong value ships
    silently: weecfg merges the stanza with conditional_merge, which fills in
    absent keys only and never rewrites an existing weewx.conf."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    @classmethod
    def install_module(cls):
        """install.py, loaded as a module.  Loading it needs
        weecfg.extension imported first: that module aliases itself as
        'setup' in sys.modules for installers written against the pre-5.0
        name, which is what install.py's own import resolves through."""
        importlib.import_module('weecfg.extension')  # registers the alias
        spec = importlib.util.spec_from_file_location(
            'purple_install', os.path.join(cls.REPO_DIR, 'install.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @classmethod
    def installer_config(cls):
        """install.py's config stanza, whichever form it is written in."""
        return cls.install_module().PurpleInstaller()['config']

    def test_version_is_in_lockstep(self):
        """The version lives in three places and they must agree:
        install.py's version=, WEEWX_PURPLE_VERSION in purple.py, and
        [Extras] version in skins/purple/skin.conf.  A release that bumps
        two of the three ships a skin reporting the wrong version, which
        nothing else would catch."""
        installer_version = self.install_module().PurpleInstaller()['version']
        skin = configobj.ConfigObj(
            os.path.join(self.REPO_DIR, 'skins', 'purple', 'skin.conf'),
            encoding='utf-8', file_error=True)
        self.assertEqual(installer_version, user.purple.WEEWX_PURPLE_VERSION)
        self.assertEqual(skin['Extras']['version'],
                         user.purple.WEEWX_PURPLE_VERSION)

    def test_html_root_is_a_bare_subdirectory(self):
        """HTML_ROOT must NOT carry a public_html prefix.  weecfg prepends the
        installation's own StdReport HTML_ROOT at install time
        (ExtensionEngine.install_config -> prepend_path), so 'purple' becomes
        public_html/purple -- or whatever that installation uses.  Writing
        'public_html/purple' here would land the report in
        public_html/public_html/purple."""
        report = self.installer_config()['StdReport']['PurpleReport']
        self.assertEqual(report['HTML_ROOT'], 'purple')
        self.assertEqual(report['skin'], 'purple')

    def test_demo_report_is_enabled_by_default(self):
        # The sample report is meant to render without the user turning it on.
        report = self.installer_config()['StdReport']['PurpleReport']
        self.assertTrue(weeutil.weeutil.to_bool(report['enable']))

    SOURCE_SECTIONS = ['Proxy1', 'Proxy2', 'Proxy3', 'Proxy4',
                       'Sensor1', 'Sensor2']

    # A commented-out assignment: '#timeout = 1', never a prose comment,
    # which always has a space after the '#'.
    COMMENTED_OPTION_RE = re.compile(r'^(\s*)#(\w+)\s*=\s*(.+?)\s*$')
    SECTION_RE = re.compile(r'^\s*(\[+)([^\]]+)\]+\s*$')

    @classmethod
    def commented_options(cls):
        """install.py's commented-out assignments, as {section: {option:
        value}} -- 'Purple' for the ones at that level, the source section's
        own name for the rest.  Read out of CONFIG as text because a
        commented-out option is by definition absent from the parsed
        object."""
        found = {}
        section = None
        for line in cls.install_module().CONFIG.splitlines():
            header = cls.SECTION_RE.match(line)
            if header:
                section = header.group(2).strip()
                continue
            option = cls.COMMENTED_OPTION_RE.match(line)
            if option:
                found.setdefault(section, {})[option.group(2)] = option.group(3)
        return found

    def test_live_options_are_the_ones_with_no_default(self):
        """What stays live is what the code cannot supply for itself: the
        source on/off switches and the hostname placeholders the user has to
        replace.  Everything with a real fallback is commented out, so it is
        absent from the parsed stanza -- which is what lets the code's own
        default govern.

        The live keys are pinned as a COMPLETE SET, not by checking that
        today's commented-out options are absent.  A named-absence check only
        guards the options that already exist: a release that adds a new one
        live -- `retries = 3` in the stanza against a `get('retries', 5)` in
        the code -- would be the very drift this scheme exists to prevent, and
        would sail past a test that only looks for port and timeout.  Adding a
        live key here has to be a deliberate act that edits this test.

        Values are compared through to_bool because a ConfigObj stanza yields
        strings where a plain dict yields bools, and purple.py coerces on
        read."""
        purple = self.installer_config()['Purple']
        # Every [Purple] scalar is commented out; only the source subsections
        # remain.  .scalars is ConfigObj's list of an section's non-section
        # keys, so this is the complete set, not a spot check.
        self.assertEqual(purple.scalars, [])
        for name in self.SOURCE_SECTIONS:
            source = purple[name]
            self.assertEqual(sorted(source.scalars), ['enable', 'hostname'],
                             name)
            # Sensor1 is on so that a fresh install works with no proxy.
            self.assertEqual(weeutil.weeutil.to_bool(source['enable']),
                             name == 'Sensor1', name)
        self.assertEqual(purple['Proxy1']['hostname'], 'proxy1')
        self.assertEqual(purple['Proxy2']['hostname'], 'proxy2')
        self.assertEqual(purple['Proxy3']['hostname'], 'proxy3')
        self.assertEqual(purple['Proxy4']['hostname'], 'proxy4')
        self.assertEqual(purple['Sensor1']['hostname'], 'purple-air')
        self.assertEqual(purple['Sensor2']['hostname'], 'purple-air2')

    def test_placeholder_hostnames_are_marked_as_placeholders(self):
        """Every hostname carries a PLACEHOLDER -- comment.  Three kinds of
        line now share the stanza and the user has to tell them apart at a
        glance: a commented-out assignment (the value the extension supplies,
        uncomment only to pin it), a live setting that means what it says
        (enable), and a live setting whose value is deliberately fake.  Only
        the last kind breaks the extension if it is ignored, and it is the one
        that looks most like a working setting -- 'hostname = proxy1' is
        syntactically indistinguishable from a real answer.  The marker is
        what the comment leads with rather than something buried at the end of
        the prose.  weewx-celestial marks its placeholders the same way."""
        purple = self.installer_config()['Purple']
        for name in self.SOURCE_SECTIONS:
            section = purple[name]
            # ConfigObj hands back the comment block attached to the key.
            comment = ' '.join(section.comments['hostname'])
            self.assertIn('PLACEHOLDER', comment, name)

    def test_commented_options_match_the_code_defaults(self):
        """The drift guard.  A commented-out option shows the user the value
        that will actually be used, so it must equal the fallback purple.py
        applies when the key is absent -- and nothing but purple.py governs
        it once the installer stops writing it live.

        WHICH SIDE MOVES WHEN THIS FAILS IS A JUDGEMENT, NOT A FORMALITY.
        Do not make it pass by editing the commented-out assignment to match
        the code.  While the option was written live, the installer's value
        is what every fresh install has actually been running and the code's
        fallback was never reached, so editing the assignment down to the
        fallback turns the test green while silently changing what new
        stations get.  Moving the fallback to match the installer is usually
        what preserves behavior; moving the assignment is a deliberate change
        of default and belongs in changes.md.  Existing stations are
        unaffected either way -- their weewx.conf already carries the value
        the installer wrote, and an upgrade never rewrites it.

        This has now caught two instances in a week: install.py shipped
        timeout = 15 for sensors while Source fell back to 10 for years (7.1.1
        moved the code to 15), and weewx-loopdata shipped the same drift on
        loop_data_file."""
        commented = self.commented_options()
        for name in self.SOURCE_SECTIONS:
            options = dict(commented[name])
            source = Source({name: {}}, name, name.startswith('Proxy'))
            self.assertEqual(weeutil.weeutil.to_int(options.pop('port')),
                             source.port, name)
            self.assertEqual(weeutil.weeutil.to_int(options.pop('timeout')),
                             source.timeout, name)
            # Anything else commented out here is a default nothing checks.
            self.assertEqual(options, {}, name)

        # poll_secs' fallback lives in Purple.__init__, so it takes a
        # started-up service to read.  A config with no enabled source
        # neither fetches nor spawns the poller, but still parses.
        engine = mock.Mock()
        engine.console.archive_interval = 300
        options = dict(commented['Purple'])
        with mock.patch('user.purple.get_concentrations'), \
             mock.patch('user.purple.threading.Thread'):
            p = Purple(engine, {'Purple': {'Sensor1': {'enable': False,
                                                       'hostname': 's'}}})
        self.assertEqual(weeutil.weeutil.to_int(options.pop('poll_secs')),
                         p.cfg.poll_secs)
        self.assertEqual(options, {})

    def test_merged_stanza_keeps_comments_in_their_own_section(self):
        """The placement rule, checked through the real merge.  ConfigObj
        attaches a comment block to the NEXT key, so a commented-out option
        that is last in its section attaches to the section that follows and
        is written out at the PARENT's indentation, where it reads as an
        option of the parent rather than of the block it documents.  Every
        source section therefore ends with a live key (hostname).  This
        merges the stanza the way weectl does -- weeutil.config's
        conditional_merge, which transfers comments along with the keys it
        creates -- and checks that every commented-out assignment lands
        indented with the section it belongs to."""
        # A weewx.conf with no [Purple] yet.  Parsed from text rather than
        # built empty: ConfigObj takes its indent_type from what it read, and
        # a config that was never read indents nothing at all.
        merged = configobj.ConfigObj(io.StringIO(
            '[Station]\n    location = home\n'))
        weeutil.config.conditional_merge(merged, self.installer_config())
        out = io.BytesIO()
        merged.write(out)

        depth = 0
        seen = 0
        for line in out.getvalue().decode('utf-8').splitlines():
            header = self.SECTION_RE.match(line)
            if header:
                depth = len(header.group(1))
                continue
            option = self.COMMENTED_OPTION_RE.match(line)
            if option:
                seen += 1
                self.assertEqual(len(option.group(1)), 4 * depth,
                                 'wrong indentation, so it merged outside its '
                                 'section: %r' % line)
        # port and timeout in each of the six source sections, plus poll_secs.
        self.assertEqual(seen, 2 * len(self.SOURCE_SECTIONS) + 1)


class TestI18n(unittest.TestCase):
    """The sample report's translation plumbing -- the same machinery
    weewx-skyfield/celestial/loopdata ship: [Texts] is gettext-style (the
    English string IS the key; a report falls back to it one string at a
    time) and observation labels ride [Labels] [[Generic]].

    Merge order matters and is the reverse of what one expects: WeeWX
    merges lang/<lang>.conf FIRST and then merges skin.conf over it, so
    anything skin.conf repeats shadows the translation.  A lang set in
    weewx.conf ([[Defaults]] or the report section) is merged after
    skin.conf and does win.  Hence the tests below, which keep every
    translatable value out of skin.conf and in the lang files."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    SKIN_DIR = os.path.join(REPO_DIR, 'skins', 'purple')
    LANG_DIR = os.path.join(SKIN_DIR, 'lang')
    LANGUAGES = ['en', 'de', 'fr', 'nl', 'es', 'da', 'it', 'no', 'sv']
    # Seasons, which the shared vocabulary is pinned to, ships no Danish or
    # Swedish; every other language here must have a Seasons original.
    NOT_IN_SEASONS = {'da', 'sv'}

    @classmethod
    def lang_conf(cls, name: str) -> configobj.ConfigObj:
        return configobj.ConfigObj(os.path.join(cls.LANG_DIR, name),
                                   encoding='utf-8', file_error=True)

    @classmethod
    def rendered_keys(cls):
        """Every translation key the page can render, read from the
        $gettext("...")/$gettext('...') literals in the template (keys are
        single-line literals by convention)."""
        with open(os.path.join(cls.SKIN_DIR, 'index.html.tmpl'),
                  encoding='utf-8') as f:
            found = re.findall(r'\$gettext\(\s*(?:"([^"]+)"|\'([^\']+)\')\s*\)',
                               f.read())
        assert found
        return {a or b for a, b in found}

    def test_installer_lists_lang_files(self):
        # install.py imports weectl's setup module, so scrape it instead of
        # importing it.
        with open(os.path.join(self.REPO_DIR, 'install.py'),
                  encoding='utf-8') as f:
            installed = set(re.findall(r"'skins/purple/lang/(\w+\.conf)'",
                                       f.read()))
        on_disk = {name for name in os.listdir(self.LANG_DIR)
                   if name.endswith('.conf')}
        self.assertEqual(installed, on_disk)
        self.assertEqual(on_disk, {lang + '.conf' for lang in self.LANGUAGES})

    def test_en_conf_ships_exactly_what_renders(self):
        """Both directions: a rendered key missing from lang/en.conf fails,
        and an en.conf key nothing renders fails -- the English file is the
        reference dictionary for translators, and English is the identity
        translation."""
        conf = self.lang_conf('en.conf')
        shipped = dict(conf['Texts'])
        rendered = self.rendered_keys()
        self.assertEqual(sorted(rendered - set(shipped)), [],
                         'rendered but not in en.conf')
        self.assertEqual(sorted(set(shipped) - rendered), [],
                         'in en.conf but never rendered')
        # English is the identity translation: every value equals its key.
        self.assertEqual([k for k, v in shipped.items() if v != k], [])

    @classmethod
    def lang_paths(cls):
        """Every (section-path, key) a shipped lang file sets, e.g.
        (('Labels', 'Generic'), 'pm2_5')."""
        found = set()

        def walk(section, path):
            for key in section.scalars:
                found.add((path, key))
            for name in section.sections:
                walk(section[name], path + (name,))

        for lang in cls.LANGUAGES:
            walk(cls.lang_conf(lang + '.conf'), ())
        return found

    def test_skin_conf_repeats_nothing_a_lang_file_sets(self):
        """skin.conf must not set anything any lang file sets.  WeeWX merges
        skin.conf back OVER the lang file when `lang` is set in skin.conf, so
        a repeated value shadows its translation -- a German page with
        English plot titles.  The forbidden set is DERIVED from the lang
        files rather than hardcoded, so a translator who starts localizing a
        new key (say [[month_images]] x_label_format) is told that skin.conf
        must give it up, instead of having the translation silently die."""
        skin = configobj.ConfigObj(os.path.join(self.SKIN_DIR, 'skin.conf'),
                                   encoding='utf-8', file_error=True)
        clashes = []
        for path, key in sorted(self.lang_paths()):
            section = skin
            for name in path:
                if name not in section:
                    break
                section = section[name]
            else:
                if key in section:
                    clashes.append('/'.join(path + (key,)))
        self.assertEqual(clashes, [],
                         'skin.conf repeats values the lang files set')
        # And en.conf still supplies what skin.conf no longer does.
        en = self.lang_conf('en.conf')
        self.assertEqual(sorted(en['Labels']['Generic']),
                         ['pm10_0', 'pm1_0', 'pm2_5', 'pm2_5_aqi'])

    def test_skin_conf_sets_lang(self):
        """skin.conf must keep `lang = en`.  It is load-bearing now that
        skin.conf carries no labels of its own: on an install whose
        weewx.conf sets no lang, this line is the only thing that merges
        en.conf, and without it the AQI heading and both plot titles render
        as the raw observation names pm2_5_aqi / pm2_5."""
        skin = configobj.ConfigObj(os.path.join(self.SKIN_DIR, 'skin.conf'),
                                   encoding='utf-8', file_error=True)
        self.assertEqual(skin.get('lang'), 'en')

    def test_lang_files_carry_no_dead_unit_labels(self):
        """No lang file may carry [Units] [[Labels]] for aqi or aqi_color.
        purple.py registers those two in weewx.units.default_unit_label_dict
        at import, and Formatter.get_label_string consults that
        process-global dict BEFORE the one merged from the skin and lang
        files -- so an entry for them can never take effect.  Shipping one
        is a trap for a translator: it reads as translatable, and
        translating it does nothing.

        Other units are NOT banned: microgram_per_meter_cubed, which labels
        the pm2_5 plots' y axis, is not in that dict and IS reachable from a
        lang file.  Nor are [Units] [[StringFormats]]/[[TimeFormats]], which
        Formatter.fromSkinDict honors and WeeWX's own Seasons lang files
        localize."""
        for lang in self.LANGUAGES:
            labels = self.lang_conf(lang + '.conf').get('Units', {}).get(
                'Labels', {})
            for dead in ('aqi', 'aqi_color'):
                self.assertNotIn(dead, labels, lang)
        for unit, label in (('aqi', ' AQI'), ('aqi_color', ' RGB')):
            self.assertEqual(weewx.units.default_unit_label_dict[unit], label)

    def test_every_lang_file_sets_the_year_axis_format(self):
        """Every lang file -- en.conf included -- must set
        [ImageGenerator] [[year_images]] x_label_format.  A lang file is
        merged per report, so one that stays silent cannot undo another's
        setting: with [[Defaults]] lang = de and [[PurpleReport]] lang = en,
        an en.conf without this leaves the English page carrying de.conf's
        day-month axis."""
        for lang in self.LANGUAGES:
            conf = self.lang_conf(lang + '.conf')
            self.assertIn('ImageGenerator', conf, lang)
            self.assertIn('year_images', conf['ImageGenerator'], lang)
            self.assertIn('x_label_format',
                          conf['ImageGenerator']['year_images'], lang)
            fmt = conf['ImageGenerator']['year_images']['x_label_format']
            # Must be a string: an unquoted value containing a comma parses
            # as a list, which passes a truthiness check and then raises
            # TypeError inside time.strftime when the plot is drawn.
            self.assertIsInstance(fmt, str, lang)
            self.assertTrue(fmt, lang)
            if lang == 'en':
                # en.conf carries the US order; skin.conf carries none, so
                # this file is the only place the English format lives.
                self.assertEqual(fmt, '%m/%d')

    def test_lang_files_consistent(self):
        """Every shipped lang file must parse, translate exactly en.conf's
        keys (a stale key would silently never render; a missing one ships
        an untranslated string), and carry the same [Labels] and [ImageGenerator] keys en.conf
        does."""
        en = self.lang_conf('en.conf')
        for lang in self.LANGUAGES:
            conf = self.lang_conf(lang + '.conf')
            self.assertEqual(set(conf['Texts']), set(en['Texts']), lang)
            for key, val in dict(conf['Texts']).items():
                self.assertIsInstance(val, str, (lang, key))
                self.assertTrue(val, (lang, key))
            self.assertEqual(set(conf['Labels']['Generic']),
                             set(en['Labels']['Generic']), lang)
            self.assertIn('ImageGenerator', conf, lang)
            self.assertIn('year_images', conf['ImageGenerator'], lang)
            # Scalars only, and only for year_images.  A lang file may add
            # plot subsections of its own -- [[day_images]] [[[dayaqi]]]
            # [[[[pm2_5_aqi]]]] y_label, say, to localize an axis label --
            # on any plot group, and en.conf need not have them.
            self.assertEqual(set(conf['ImageGenerator']['year_images'].scalars),
                             set(en['ImageGenerator']['year_images'].scalars),
                             lang)

    def test_every_language_keeps_the_location_placeholder(self):
        """The page heading is built with
        `$gettext("{location} Air Quality").format(location=...)`, so every
        translation of that key must still carry a literal `{location}`.
        A translator who localizes the placeholder itself, or drops it,
        turns every report cycle into a KeyError or silently loses the
        station's name -- and the phrase is deliberately translated whole,
        preposition included, so it is an easy thing to get wrong."""
        key = '{location} Air Quality'
        for lang in self.LANGUAGES:
            texts = self.lang_conf(lang + '.conf')['Texts']
            self.assertIn(key, texts, lang)
            self.assertIn('{location}', texts[key], (lang, texts[key]))
            # Exactly one slot, and no other format field to trip .format().
            self.assertEqual(texts[key].count('{'), 1, (lang, texts[key]))
            self.assertEqual(texts[key].count('}'), 1, (lang, texts[key]))

    def test_matches_weewx_seasons_vocabulary(self):
        """The plot-period tabs are copied from WeeWX's own Seasons lang
        files; if a sibling weewx checkout is present, pin them to it."""
        seasons_lang = os.path.join(self.REPO_DIR, '..', 'weewx', 'src',
                                    'weewx_data', 'skins', 'Seasons', 'lang')
        if not os.path.isdir(seasons_lang):
            self.skipTest('no ../weewx checkout')
        ours = self.rendered_keys()
        for lang in self.LANGUAGES:
            if lang == 'en':
                continue
            path = os.path.join(seasons_lang, lang + '.conf')
            # Named, not skipped on a missing file: a blanket skip would stop
            # pinning a language Seasons does ship.  And a name here that
            # Seasons has since gained is stale, and fails.
            self.assertEqual(os.path.exists(path), lang not in self.NOT_IN_SEASONS, lang)
            if lang in self.NOT_IN_SEASONS:
                continue
            seasons = configobj.ConfigObj(
                os.path.join(seasons_lang, lang + '.conf'),
                encoding='utf-8', file_error=True)
            conf = self.lang_conf(lang + '.conf')
            shared = ours & set(seasons['Texts'])
            self.assertEqual(shared,
                             {'Day', 'Week', 'Month', 'Year', 'History'}, lang)
            for key in shared:
                self.assertEqual(conf['Texts'][key], seasons['Texts'][key],
                                 (lang, key))


class TestSkinCategoryTable(unittest.TestCase):
    """The sample report's template names the six EPA categories and paints a six
    segment dial.  Both key off one list, $aqi_tops, and both must keep
    step with AQI.compute_pm2_5_aqi_color() in bin/user/purple.py -- the
    page is the only place the categories are spelled out in words, and a
    palette or breakpoint change there would otherwise leave the page
    quietly mislabeling readings."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    TEMPLATE = os.path.join(REPO_DIR, 'skins', 'purple', 'index.html.tmpl')

    @classmethod
    def template(cls) -> str:
        with open(cls.TEMPLATE, encoding='utf-8') as f:
            return f.read()

    @classmethod
    def aqi_tops(cls):
        m = re.search(r'#set \$aqi_tops = \[([^\]]+)\]', cls.template())
        assert m, 'the template no longer sets $aqi_tops'
        return [int(part) for part in m.group(1).split(',')]

    def test_tops_are_the_color_boundaries(self):
        """Every ceiling in $aqi_tops is a real category boundary, and there
        are no boundaries the template does not know about."""
        tops = self.aqi_tops()
        boundaries = [aqi for aqi in range(1, 601)
                      if AQI.compute_pm2_5_aqi_color(aqi)
                      != AQI.compute_pm2_5_aqi_color(aqi - 1)]
        self.assertEqual(boundaries, [top + 1 for top in tops])

    def test_one_name_and_one_sentence_per_category(self):
        """Six ceilings' worth of categories means six names and six health
        sentences; a short list would raise IndexError mid-render, and only
        for readings that reach the missing category."""
        template = self.template()
        wanted = len(self.aqi_tops()) + 1
        for listname in ('aqi_names', 'aqi_blurbs'):
            self.assertEqual(
                len(re.findall(r'#silent \$%s\.append\(' % listname, template)),
                wanted, listname)

    def test_the_days_block_gates_on_pm2_5(self):
        """The tiles and the hourly strip must be gated on
        `$day.pm2_5.has_data`, never on `$day.pm2_5_aqi.has_data`: a NULL
        pm2_5 in the day's FIRST record makes the latter False while every
        aggregate the block reads still answers, so the block would vanish
        for the rest of the day after exactly the outage 7.0's backfill
        exists to describe.  See
        TestGetAggregate.test_a_leading_null_does_not_hide_the_days_aggregates.

        Comment lines are stripped first: the template explains this in
        prose, and the prose names the spelling it is warning against."""
        directives = '\n'.join(line for line in self.template().splitlines()
                                if not line.lstrip().startswith('##'))
        self.assertIn('#if $day.pm2_5.has_data', directives)
        self.assertNotIn('$day.pm2_5_aqi.has_data', directives)

    def test_dial_segments_are_the_extension_palette(self):
        """The dial's segment colors are literals -- the one place a color
        is not asked of the pm2_5_aqi_color xtype -- so pin them to it."""
        strokes = re.findall(r'<path d="[^"]+" fill="none" stroke="(#[0-9a-f]{6})"',
                             self.template())
        tops = self.aqi_tops()
        # One representative AQI per category: each ceiling, then a value
        # above the last ceiling for the open-ended top category.
        expected = ['#%06x' % AQI.compute_pm2_5_aqi_color(aqi)
                    for aqi in tops + [tops[-1] + 100]]
        self.assertEqual(strokes, expected)


class TestSkinRendersOnEveryPython(unittest.TestCase):
    """Issue #18: the 7.2 page did not render on Python 3.11 -- "cannot find
    'aqi_tops'".  Cheetah compiles `$name` to a lookup in the locals of the
    frame evaluating it.  A comprehension ran in a frame of its own until
    Python 3.12 (PEP 709), and a generator expression or a lambda still does,
    so a #set variable read inside one is not found.  From 3.12 on the page
    renders either way, so rendering it here would not catch this; the
    template is compiled instead, and the generated Python searched."""

    TEMPLATE = TestSkinCategoryTable.TEMPLATE

    @staticmethod
    def nested_frame_lookups(source: str) -> List[str]:
        """The #set variables `source` reads from inside a comprehension,
        generator expression or lambda.  A comprehension's first iterable is
        evaluated in the enclosing frame and so is not searched, and neither
        are its own loop variables or a lambda's arguments.  A name nothing
        assigns comes from the search list, which every frame reaches."""
        tree = ast.parse(str(Compiler(source=source)))
        assigned = {node.id for node in ast.walk(tree)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                own = {name.id for gen in node.generators
                       for name in ast.walk(gen.target) if isinstance(name, ast.Name)}
                inner = ([node.key, node.value] if isinstance(node, ast.DictComp)
                         else [node.elt])
                inner += [cond for gen in node.generators for cond in gen.ifs]
                inner += [gen.iter for gen in node.generators[1:]]
            elif isinstance(node, ast.Lambda):
                own = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}
                inner = [node.body]
            else:
                continue
            for part in inner:
                for call in ast.walk(part):
                    if (isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id in ('VFFSL', 'VFSL')
                            and len(call.args) > 1
                            and isinstance(call.args[1], ast.Constant)
                            and isinstance(call.args[1].value, str)):
                        name = call.args[1].value.split('.')[0]
                        if name in assigned and name not in own:
                            found.append(name)
        return found

    def test_the_page_reads_no_set_variable_from_a_nested_frame(self):
        with open(self.TEMPLATE, encoding='utf-8') as f:
            self.assertEqual(self.nested_frame_lookups(f.read()), [])

    def test_the_search_agrees_with_cheetah(self):
        """The oracle: an empty result above proves nothing unless the search
        flags what fails.  Each case is also rendered, so the verdict is
        Cheetah's own.  The comprehension fails only before 3.12; the
        generator expression and the lambda fail on every Python, and so show
        the search is right on this one."""
        head = '#set $tops = [50, 100]\n#set $aqi = 75\n'
        cases = [
            ('$len([t for t in $tops if $aqi > t])', ['aqi'], sys.version_info >= (3, 12)),
            ('$len(list(t for t in $tops if $aqi > t))', ['aqi'], False),
            ('#set $f = lambda t: t > $aqi\n$f(1)', ['aqi'], False),
            ('$len([$t for $t in $tops if $t > 60])', [], True),
            ('$len(list(t for t in $tops if t > 60))', [], True),
            ('$len(list(t for t in $tops if $day > t))', [], True),
        ]
        for body, flagged, renders in cases:
            source = head + body + '\n'
            with self.subTest(body=body):
                self.assertEqual(self.nested_frame_lookups(source), flagged)
                try:
                    str(Template(source=source, searchList=[{'day': 60}]))
                    rendered = True
                except NotFound:
                    rendered = False
                self.assertEqual(rendered, renders)


# The station zone the DST tests run in, and how to enter and leave it.
# past_spans itself never reads the zone; the shipped code it replaced did,
# and the page's labels do.
PACIFIC = 'America/Los_Angeles'

def enter_zone(zone: str):
    """Switch the process to `zone`; returns what restore_zone needs."""
    saved = os.environ.get('TZ')
    os.environ['TZ'] = zone
    time.tzset()
    return saved

def restore_zone(saved) -> None:
    """Put TZ back as it was -- deleted if it was unset, never set to ''
    (which would leave the process on UTC)."""
    if saved is None:
        os.environ.pop('TZ', None)
    else:
        os.environ['TZ'] = saved
    time.tzset()

def utc(*fields) -> int:
    """A UTC epoch.  Report times are named this way because a local time
    in the repeated hour (01:10 on fall-back day) names two instants."""
    return calendar.timegm(fields + (0,) * (6 - len(fields)))

# Report times across both 2026-2027 clock changes in the Pacific zone.
FALL_0110_PDT = utc(2026, 11, 1, 8, 10)     # first pass of the repeated hour
FALL_0110_PST = utc(2026, 11, 1, 9, 10)     # second pass
FALL_0310_PST = utc(2026, 11, 1, 11, 10)
FALL_2330_PST = utc(2026, 11, 2, 7, 30)     # the day after, still affected
SPRING_0305_PDT = utc(2027, 3, 14, 10, 5)
SPRING_1005_PDT = utc(2027, 3, 14, 17, 5)
SPRING_0230_PDT = utc(2027, 3, 15, 9, 30)   # the day after, still affected
DST_REPORT_TIMES = (FALL_0110_PDT, FALL_0110_PST, FALL_0310_PST, FALL_2330_PST,
                    SPRING_0305_PDT, SPRING_1005_PDT, SPRING_0230_PDT)


class TestPastSpans(unittest.TestCase):
    """past_spans: the sample report's hourly strip is the last 24 ELAPSED
    hours.  It replaced $span($hour_delta=24)...series(aggregate_interval=
    3600), whose window and buckets both stepped the wall clock: across a
    clock change, 25 or 23 hours, a 7200 s bucket, and in the repeated hour
    no newest hour at all.  Driven with a real TimespanBinder standing in
    for $day, over an in-memory archive, the AQI xtype first in the chain
    as Purple.__init__ puts it."""

    @classmethod
    def setUpClass(cls):
        cls.saved_zone = enter_zone(PACIFIC)

    @classmethod
    def tearDownClass(cls):
        restore_zone(cls.saved_zone)

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            "CREATE TABLE archive (dateTime INTEGER PRIMARY KEY, usUnits INTEGER, "
            "`interval` INTEGER, pm2_5 REAL)")
        self.manager = FakeDBManager(self.conn)
        self.aqi = AQI()
        weewx.xtypes.xtypes.insert(0, self.aqi)

    def tearDown(self):
        weewx.xtypes.xtypes.remove(self.aqi)
        self.conn.close()

    def fill(self, rows) -> None:
        """Insert (dateTime, pm2_5) rows and set the archive's first and last
        timestamps, as a manager opened over them would have them."""
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)",
                              [(ts, weewx.US, 5, pm) for ts, pm in rows])
        first, last = self.conn.execute(
            "SELECT MIN(dateTime), MAX(dateTime) FROM archive").fetchone()
        self.manager.first_timestamp = first
        self.manager.last_timestamp = last

    def day(self, report_time: int) -> weewx.tags.TimespanBinder:
        """What the template passes as $day: the day's binder, whose
        database lookup reaches this archive."""
        return weewx.tags.TimespanBinder(
            weeutil.weeutil.archiveDaySpan(report_time),
            lambda binding=None: self.manager, None, 'day')

    def steady_archive(self, report_time: int, hours: int = 30) -> None:
        """Five-minute records with pm2_5 9.0 (AQI 50) from `hours` before the
        report time through it."""
        self.fill((ts, 9.0) for ts in range(report_time - hours * 3600, report_time + 1, 300))

    def test_24_elapsed_hours_ending_at_the_report_time(self):
        for report_time in DST_REPORT_TIMES:
            with self.subTest(report=weeutil.weeutil.timestamp_to_string(report_time)):
                self.refill(report_time)
                spans = past_spans(self.day(report_time), report_time, 24, 3600)
                self.assertEqual(len(spans), 24)
                for i, span in enumerate(spans):
                    self.assertEqual(span.timespan.start, report_time - (24 - i) * 3600)
                    self.assertEqual(span.timespan.stop, report_time - (23 - i) * 3600)
                self.assertEqual(spans[-1].end.raw, report_time)

    def refill(self, report_time: int) -> None:
        """Replace the archive with steady_archive's, for another report time."""
        self.conn.execute("DELETE FROM archive")
        self.steady_archive(report_time)

    def test_records_at_both_ends_land_in_their_cells(self):
        """A reading 60 s before the report time is in the NEWEST cell -- the
        hour the shipped code dropped in the repeated hour -- and one 60 s
        into the window is in the oldest."""
        for report_time in DST_REPORT_TIMES:
            with self.subTest(report=weeutil.weeutil.timestamp_to_string(report_time)):
                self.conn.execute("DELETE FROM archive")
                self.fill([(report_time - 30 * 3600, 9.0),          # the archive's start
                           (report_time - 24 * 3600 + 60, 35.4),    # AQI 100
                           (report_time - 60, 55.4),                # AQI 150
                           (report_time, None)])                    # the report record
                spans = past_spans(self.day(report_time), report_time, 24, 3600)
                self.assertEqual(spans[0].pm2_5_aqi.avg.raw, 100)
                self.assertEqual(spans[-1].pm2_5_aqi.avg.raw, 150)
                self.assertEqual(spans[-1].pm2_5_aqi_color.avg.raw,
                                 AQI.compute_pm2_5_aqi_color(150))
                self.assertIsNone(spans[12].pm2_5_aqi.avg.raw)      # an hour with no data

    def test_a_young_archive_gets_only_its_own_hours(self):
        """The first record exactly 3 h before the report time: the span that
        ENDS at it is left out, as WeeWX 5's get_series leaves out its
        buckets, so 3 spans, not 4."""
        report_time = FALL_0110_PST
        self.fill((ts, 9.0) for ts in range(report_time - 3 * 3600, report_time + 1, 300))
        spans = past_spans(self.day(report_time), report_time, 24, 3600)
        self.assertEqual([s.timespan.stop for s in spans],
                         [report_time - 7200, report_time - 3600, report_time])

    def test_an_empty_archive_gets_none(self):
        self.manager.first_timestamp = self.manager.last_timestamp = None
        self.assertEqual(past_spans(self.day(FALL_0110_PST), FALL_0110_PST, 24, 3600), [])

    def test_no_span_starts_after_the_last_record(self):
        """A report time past the end of the archive (last record 5 h
        before it): spans from the first that starts at or after the last
        record are left out, so the newest ends at that record."""
        report_time = FALL_0310_PST
        self.fill((ts, 9.0) for ts in range(report_time - 30 * 3600,
                                            report_time - 5 * 3600 + 1, 300))
        spans = past_spans(self.day(report_time), report_time, 24, 3600)
        self.assertEqual(len(spans), 19)
        self.assertEqual(spans[-1].timespan.stop, report_time - 5 * 3600)

    def test_spans_carry_days_formatting(self):
        """The spans are built from $day's own formatter and converter and in
        the 'day' context, so they format as $day (and $span) do."""
        report_time = FALL_0110_PST
        self.steady_archive(report_time)
        day = self.day(report_time)
        span = past_spans(day, report_time, 24, 3600)[0]
        self.assertIs(span.formatter, day.formatter)
        self.assertIs(span.converter, day.converter)
        self.assertEqual(span.context, 'day')


# The columns of WeeWX's wview_extended schema the sample report reads.  The
# full schema costs a daily summary table per column (over a hundred), which
# makes an archive take seconds to build.
REPORT_COLUMNS = ('pm1_0', 'pm2_5', 'pm10_0')

def make_archive(directory: str, records) -> dict:
    """A real SQLite archive with daily summaries under `directory`, holding
    REPORT_COLUMNS and `records`.  Returns the database dict."""
    schema = {
        'table': [('dateTime', 'INTEGER NOT NULL UNIQUE PRIMARY KEY'),
                  ('usUnits', 'INTEGER NOT NULL'),
                  ('interval', 'INTEGER NOT NULL')]
                 + [(name, 'REAL') for name in REPORT_COLUMNS],
        'day_summaries': [(name, 'scalar') for name in REPORT_COLUMNS],
    }
    db_dict = {'database_name': 'weewx.sdb', 'driver': 'weedb.sqlite',
               'SQLITE_ROOT': directory}
    with weewx.manager.DaySummaryManager.open_with_create(db_dict, schema=schema) as manager:
        manager.addRecord(list(records), log_success=False)
    return db_dict


class TestSkinRender(unittest.TestCase):
    """The sample report rendered by WeeWX's own report engine -- the path
    weewxd's report thread and `weectl report run` take -- over real
    archives, CheetahGenerator only (no plots are drawn), in the Pacific
    zone.  This runs the template's own `#from user.purple import
    past_spans` and its call, which nothing else in the suite executes.
    (The import is a hit on the module this suite already loaded; weewxd's
    sys.path setup is not exercised here.)

    - fall: reported at 01:10 PST, the second pass of the repeated hour,
      with pm2_5 missing for one hour.
    - spring: reported at 10:05 PDT on spring-forward day, every hour AQI
      100 (Moderate), German, with lang given as the locale-style spec
      de.UTF-8.
    - modifier: lang de@euro, a locale spec with a modifier and no country.
    - locale: lang de_DE.UTF-8, with $lang handed over as written, as WeeWX
      4.6-5.0 did."""

    REPO_DIR = TestSkinCategoryTable.REPO_DIR

    html: Dict[str, str] = {}

    @classmethod
    def setUpClass(cls):
        cls.saved_zone = enter_zone(PACIFIC)
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        cls.aqi = AQI()
        weewx.xtypes.xtypes.insert(0, cls.aqi)
        gap = (FALL_0110_PST - 5 * 3600, FALL_0110_PST - 4 * 3600)
        try:
            cls.html = {
                'fall': cls.render('fall', FALL_0110_PST, 'en',
                                   lambda ts: None if gap[0] < ts <= gap[1] else 9.0),
                'spring': cls.render('spring', SPRING_1005_PDT, 'de.UTF-8',
                                     lambda ts: 35.4),
                'modifier': cls.render('modifier', FALL_0310_PST, 'de@euro',
                                       lambda ts: 9.0),
            }
            # WeeWX 4.6-5.0 handed $lang over exactly as written; 5.1's
            # SkinInfo strips the country.  Stand in for the older ones.
            unreduced = weewx.cheetahgenerator.SkinInfo.__init__
            def as_written(self, generator):
                unreduced(self, generator)
                self.lang = generator.skin_dict.get('lang', 'en')
            with mock.patch.object(weewx.cheetahgenerator.SkinInfo, '__init__', as_written):
                cls.html['locale'] = cls.render('locale', FALL_0310_PST, 'de_DE.UTF-8',
                                                lambda ts: 9.0)
        finally:
            weewx.xtypes.xtypes.remove(cls.aqi)
            restore_zone(cls.saved_zone)

    @classmethod
    def render(cls, name: str, report_time: int, lang: str, pm2_5) -> str:
        """Render index.html over half-hourly records from 26 h before
        `report_time` through it, pm2_5 given by `pm2_5(ts)`."""
        root = os.path.join(cls.tmp, name)
        os.makedirs(root)
        records = [dict(dateTime=ts, usUnits=weewx.US, interval=30,
                        pm1_0=3.0, pm2_5=pm2_5(ts), pm10_0=12.0)
                   for ts in range(report_time - 26 * 3600, report_time + 1, 1800)]
        make_archive(root, records)
        html_root = os.path.join(root, 'html')
        config_dict = configobj.ConfigObj({
            'WEEWX_ROOT': root,
            'Station': {'location': 'Palo Alto', 'latitude': '37.4', 'longitude': '-122.1',
                        'altitude': ['30', 'foot'], 'station_type': 'Simulator'},
            'StdArchive': {'data_binding': 'wx_binding'},
            'StdReport': {
                'SKIN_ROOT': os.path.join(cls.REPO_DIR, 'skins'),
                'HTML_ROOT': html_root,
                'PurpleReport': {
                    'skin': 'purple', 'enable': 'true', 'lang': lang,
                    'HTML_ROOT': html_root,
                    'Generators': {'generator_list': 'weewx.cheetahgenerator.CheetahGenerator'},
                },
            },
            'DataBindings': {'wx_binding': {
                'database': 'archive_sqlite', 'table_name': 'archive',
                'manager': 'weewx.manager.DaySummaryManager',
                'schema': 'weewx.schemas.wview_extended.schema'}},
            'Databases': {'archive_sqlite': {'database_name': 'weewx.sdb',
                                             'database_type': 'SQLite'}},
            'DatabaseTypes': {'SQLite': {'driver': 'weedb.sqlite', 'SQLITE_ROOT': root}},
        })
        stn_info = weewx.station.StationInfo(**config_dict['Station'])
        with weewx.manager.DBBinder(config_dict) as db_binder:
            record = db_binder.get_manager('wx_binding').getRecord(report_time)
        weewx.reportengine.StdReportEngine(
            config_dict, stn_info, record=record, gen_ts=report_time).run(['PurpleReport'])
        path = os.path.join(html_root, 'index.html')
        if not os.path.exists(path):
            return ''   # the template failed; each test says so in its own terms
        with open(path, encoding='utf-8') as f:
            return f.read()

    def page(self, name: str) -> str:
        html = self.html[name]
        self.assertTrue(html, '%s: the template did not render (see the log)' % name)
        return html

    @staticmethod
    def cell_titles(html: str) -> List[str]:
        block = html.split('<div class="strip-cells">', 1)[1].split('</div>', 1)[0]
        return [html_module.unescape(t) for t in re.findall(r'title="([^"]*)"', block)]

    @staticmethod
    def axis(html: str) -> List[str]:
        block = html.split('<div class="strip-axis">', 1)[1].split('</div>', 1)[0]
        return re.findall(r'<span>([^<]*)</span>', block)

    def test_fall_back_strip_is_24_hours_with_the_newest_hour(self):
        """01:10 PST: 24 cells, the newest ending at the report time, and the
        clock's 01:10 twice, in the two adjacent newest cells.  The shipped
        code gave 24 cells whose newest ended at 01:10 PDT -- an hour early."""
        titles = self.cell_titles(self.page('fall'))
        self.assertEqual(len(titles), 24)
        self.assertEqual([t[:5] for t in titles[-2:]], ['01:10', '01:10'])
        self.assertEqual(titles[-1], '01:10: 50 AQI')
        self.assertEqual(titles[0][:5], '03:10')    # 23 elapsed h back: 03:10 PDT the day before

    def test_an_hour_with_no_data_is_a_gray_cell_in_place(self):
        """pm2_5 missing for the hour ending 4 elapsed hours before the
        report: that cell is gray and carries only its time, and every other
        cell has its AQI.  Four hours before 01:10 PST is 22:10 PDT, since
        the clock went back an hour in between."""
        html = self.page('fall')
        titles = self.cell_titles(html)
        self.assertEqual(titles[19], '22:10')
        self.assertEqual([i for i, t in enumerate(titles) if ':' not in t[5:]], [19])
        self.assertIn('<span style="background:#e7ebef;" title="22:10"></span>', html)

    def test_spring_forward_strip_is_24_hours(self):
        """10:05 PDT on spring-forward day: 24 cells, 02:xx never appears, and
        the first and last labels are both 10:05, a day apart."""
        html = self.page('spring')
        titles = self.cell_titles(html)
        self.assertEqual(len(titles), 24)
        self.assertFalse([t for t in titles if t.startswith('02:')])
        self.assertEqual(self.axis(html), ['10:05', '18:05', '03:05', '10:05'])

    def test_the_hours_above_good_tile_counts_24_hours(self):
        """Every hour reads AQI 100, above Good, and the tile counts the
        strip's cells: 24 on spring-forward day, where the shipped code
        counted 23."""
        self.assertIn('<div class="v">24</div>', self.page('spring'))

    def test_html_lang_is_the_language_alone(self):
        """WeeWX finds the lang FILE for a spec like de.UTF-8 (it strips the
        encoding), but passes $lang through with the encoding or modifier
        still on it -- and before 5.1 with the country too (de_DE.UTF-8).
        None is a valid BCP 47 tag; the page's lang attribute must be the
        bare language."""
        self.assertIn('<html lang="en">', self.page('fall'))
        self.assertIn('<html lang="de">', self.page('spring'))     # the encoding, on this WeeWX
        self.assertIn('<html lang="de">', self.page('modifier'))   # the modifier, on this WeeWX
        self.assertIn('<html lang="de">', self.page('locale'))     # the country, on 4.6-5.0

    def test_only_weewxs_own_columns_are_assumed(self):
        """What make_archive's trimmed schema stands in for: every column it
        builds is in WeeWX's own schema."""
        import weewx.schemas.wview_extended as wview_extended
        names = {name for name, _ in wview_extended.schema['table']}
        self.assertTrue(set(REPORT_COLUMNS) <= names)


class TestNoWallClockSpans(unittest.TestCase):
    """No template in the skin builds a trailing window or buckets on the
    wall clock: $span(...), .series(...) with aggregate_interval, and
    .spans(...) all step it (weeutil's archiveSpanSpan and intervalgen), so
    they come out 23 or 25 hours across a clock change.  The strip uses
    past_spans instead.  Comment lines are stripped first, because the
    template's own prose names what it avoids."""

    SKIN_DIR = os.path.join(TestSkinCategoryTable.REPO_DIR, 'skins', 'purple')

    def test_no_wall_clock_spans_in_the_templates(self):
        templates = [name for name in os.listdir(self.SKIN_DIR)
                     if name.endswith(('.tmpl', '.inc'))]
        self.assertTrue(templates)
        for name in templates:
            with open(os.path.join(self.SKIN_DIR, name), encoding='utf-8') as f:
                code = '\n'.join(line for line in f.read().splitlines()
                                 if not line.lstrip().startswith('##'))
            for banned in ('$span(', '.series(', 'aggregate_interval', '.spans('):
                with self.subTest(template=name, banned=banned):
                    self.assertNotIn(banned, code)


class TestWeewxVersionFloor(unittest.TestCase):
    """The 4.6 floor: the sample report's $gettext/$lang arrived in WeeWX 4.6.0."""

    def check(self, version: str) -> bool:
        with mock.patch.object(weewx, '__version__', version):
            return user.purple.weewx_version_at_least((4, 6))

    def test_rejects_below_4_6(self):
        for version in ['3.9.2', '4', '4.0.0', '4.1.1', '4.5.1', '4.5.1a1']:
            self.assertFalse(self.check(version), version)

    def test_accepts_4_6_and_later(self):
        for version in ['4.6', '4.6.0', '4.6.2', '4.9.1', '5', '5.0.0',
                        '5.1.0b1', '5.5.0']:
            self.assertTrue(self.check(version), version)

    def test_prerelease_suffixes_in_the_compared_components(self):
        """The non-digit stripper only matters when the suffix lands in a
        component that is actually compared -- '4.5.1a1' slices to ['4','5']
        and never reaches it.  These do reach it.  A 4.6 beta counts as 4.6:
        it carries the $gettext support this floor is about."""
        for version in ['4.6b1', '4.6rc1', '4.10rc1', '5.0b2']:
            self.assertTrue(self.check(version), version)
        for version in ['4.5b1', '4.0rc1', '3.9b1']:
            self.assertFalse(self.check(version), version)

    def test_accepts_the_4_10_series(self):
        """The regression a plain string compare would reintroduce: as text,
        '4.10.0' sorts BELOW '4.6', so the last WeeWX 4 series would be
        refused."""
        self.assertTrue('4.10.0' < '4.6')          # the trap itself
        for version in ['4.10.0', '4.10.1', '4.10.2']:
            self.assertTrue(self.check(version), version)

    def test_installer_check_agrees(self):
        """install.py carries its own copy (it cannot import the extension);
        the two must not drift."""
        installer = TestInstallerConfig.install_module()
        for version in ['3.9.2', '4.0.0', '4.5.1', '4.6', '4.10.2', '5.5.0']:
            with mock.patch.object(weewx, '__version__', version):
                self.assertEqual(installer.weewx_version_at_least((4, 6)),
                                 self.check(version), version)


if __name__ == '__main__':
    unittest.main()
