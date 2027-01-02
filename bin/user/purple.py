# Copyright 2020-2027 by John A Kline <john@johnkline.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.

"""
WeeWX module that records PurpleAir air quality sensor readings.
"""

import json
import logging
import math
import requests
import socket
import sys
import threading
import time

from dateutil import tz
from dateutil.parser import parse
from dateutil.parser import ParserError

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# Only the top-level weewx package is imported before the version checks
# below: weewx.xtypes arrived in WeeWX 4.2, so importing it first would fail
# with a ModuleNotFoundError traceback on an older WeeWX instead of the
# refusal these checks are here to give.  The rest of the imports follow the
# checks.
import weewx

log = logging.getLogger(__name__)

WEEWX_PURPLE_VERSION = "7.3.2"

if sys.version_info[0] < 3 or (sys.version_info[0] == 3 and sys.version_info[1] < 7):
    raise weewx.UnsupportedFeature(
        "weewx-purple requires Python 3.7 or later, found %s.%s" % (sys.version_info[0], sys.version_info[1]))

def weewx_version_at_least(minimum: Tuple[int, ...]) -> bool:
    """Is the running WeeWX at least `minimum` (e.g. (4, 6))?

    Compared as integers, not as text: WeeWX 4.10 sorts BELOW "4.6" as a
    string, so a plain comparison would reject the whole 4.10 series (the
    last of WeeWX 4).  weeutil's own version_compare cannot be used here --
    it arrived after 4.6, so it is missing from some of the versions this
    has to reject.
    """
    running = []
    for chunk in weewx.__version__.split('.')[:len(minimum)]:
        digits = ''
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        running.append(int(digits) if digits else 0)
    return tuple(running) >= minimum

# The demo skin's template uses $gettext and $lang, which arrived in WeeWX
# 4.6.0 (02/04/2022).  On an earlier WeeWX the page renders the placeholders
# literally rather than falling back to English.
if not weewx_version_at_least((4, 6)):
    raise weewx.UnsupportedFeature(
        "weewx-purple requires WeeWX 4.6 or later, found %s" % weewx.__version__)

import weeutil.logger
import weeutil.weeutil
import weewx.accum
import weewx.tags
import weewx.units
import weewx.xtypes

from weewx.units import ValueTuple
from weeutil.weeutil import timestamp_to_string
from weeutil.weeutil import to_bool
from weeutil.weeutil import to_float
from weeutil.weeutil import to_int
from weewx.engine import StdService

# Set up observation types not in weewx.units

weewx.units.USUnits['air_quality_index']       = 'aqi'
weewx.units.MetricUnits['air_quality_index']   = 'aqi'
weewx.units.MetricWXUnits['air_quality_index'] = 'aqi'

weewx.units.USUnits['air_quality_color']       = 'aqi_color'
weewx.units.MetricUnits['air_quality_color']   = 'aqi_color'
weewx.units.MetricWXUnits['air_quality_color'] = 'aqi_color'

weewx.units.default_unit_label_dict['aqi']  = ' AQI'
weewx.units.default_unit_label_dict['aqi_color'] = ' RGB'

weewx.units.default_unit_format_dict['aqi']  = '%d'
weewx.units.default_unit_format_dict['aqi_color'] = '%d'

weewx.units.obs_group_dict['pm2_5_aqi'] = 'air_quality_index'
weewx.units.obs_group_dict['pm2_5_aqi_color'] = 'air_quality_color'

class Source:
    def __init__(self, config_dict, name, is_proxy):
        self.is_proxy = is_proxy
        # Raise KeyError if name not in dictionary.
        source_dict = config_dict[name]
        self.enable = to_bool(source_dict.get('enable', False))
        self.hostname = source_dict.get('hostname', '')
        if is_proxy:
            self.port = to_int(source_dict.get('port', 8000))
            # A proxy answers out of its own database on the local network,
            # and this timeout also bounds the archive backfill, which runs on
            # weewx's main thread once per archive record.  A proxy that has
            # not answered in a second is down.
            self.timeout = to_int(source_dict.get('timeout', 1))
        else:
            self.port = to_int(source_dict.get('port', 80))
            # A sensor's own processor is slow and easily overwhelmed, so
            # give it more room than a proxy.
            self.timeout = to_int(source_dict.get('timeout', 15))

@dataclass
class Concentrations:
    timestamp       : float
    pm1_0           : float
    pm10_0          : float
    pm2_5_cf_1      : float
    pm2_5_cf_1_b    : Optional[float]
    current_temp_f  : int
    current_humidity: int

# The observations this extension contributes to loop packets and, when a
# proxy can answer for the period, to archive records.
PM_OBS: List[str] = ['pm1_0', 'pm2_5', 'pm10_0']

# What a proxy's /json covers: an average of the last two minutes.  It can
# stand in for an archive period that closed within that span, and for no
# other -- see Purple.backfill_values.
TWO_MINUTE_AVERAGE_SECS: int = 120

@dataclass
class Configuration:
    lock            : threading.Lock
    concentrations  : Optional[Concentrations] # Controlled by lock
    poll_secs       : int                      # Immutable
    fresh_secs      : int                      # Immutable
    sources         : List[Source]             # Immutable

def datetime_from_reading(dt_str):
    dt_str = dt_str.replace('z', 'UTC')
    tzinfos = {'CST': tz.gettz("UTC")}
    return parse(dt_str, tzinfos=tzinfos)

def outage_length(since: float, now: float) -> str:
    """How long readings were stale, as the line saying they are fresh
    again gives it: whole minutes, which a log reader can take as
    `after (\\d+) min` to tell a blip from an outage."""
    return '%d min' % round((now - since) / 60)


def reraise_if_terminate(e: BaseException) -> None:
    """weewxd stops by raising Terminate from its SIGTERM signal handler --
    inside whatever the main thread is executing at that instant.  Every
    broad exception handler on a main-thread path must call this first and
    hand the exception back, or weewx cannot shut down.

    Asked of the class weewxd's own main loop catches, as the running
    weewxd defines it: in sys.modules['__main__'] when weewxd.py runs as a
    script, in sys.modules['weewxd'] under the console script.  (Importing
    weewxd here would run it again and make a third class.)  Not by name --
    a library's class called Terminate is not the shutdown.  Where neither
    module defines one (weectl report run) nothing can raise it, and
    nothing is re-raised."""
    for name in ('__main__', 'weewxd'):
        cls = getattr(sys.modules.get(name), 'Terminate', None)
        if isinstance(cls, type) and issubclass(cls, BaseException) and isinstance(e, cls):
            raise e

def compute_pm_values(concentrations: Concentrations) -> Dict[str, float]:
    """The pm values this extension contributes for a set of concentrations.
    Both the loop path and the archive backfill go through here, so the stored
    pm2_5 is the same US EPA corrected value either way (never pm2_5_atm).  An
    observation is absent from the returned dict when its inputs are missing."""
    values: Dict[str, float] = {}
    if concentrations.pm1_0 is not None:
        values['pm1_0'] = concentrations.pm1_0
    if concentrations.pm2_5_cf_1_b is not None:
        b_reading = concentrations.pm2_5_cf_1_b
    else:
        b_reading = concentrations.pm2_5_cf_1 # Dup A sensor reading
    if (concentrations.pm2_5_cf_1 is not None
            and b_reading is not None
            and concentrations.current_humidity is not None
            and concentrations.current_temp_f is not None):
        values['pm2_5'] = AQI.compute_pm2_5_us_epa_correction(
                concentrations.pm2_5_cf_1, b_reading,
                concentrations.current_humidity, concentrations.current_temp_f)
    if concentrations.pm10_0 is not None:
        values['pm10_0'] = concentrations.pm10_0
    return values

def get_concentrations(cfg: Configuration):
    for source in cfg.sources:
        if source.enable:
            record = collect_data(source.hostname,
                                  source.port,
                                  source.timeout,
                                  source.is_proxy)
            if record is not None:
                log.debug('get_concentrations: source: %s' % record)
                reading_ts = to_int(record['dateTime'])
                age_of_reading = time.time() - reading_ts
                # Ignore old readings.  We can't accept a reading of age
                # fresh_secs (or close to it) because the reading will age
                # out before the next poll.  Reduce fresh_secs - poll_secs
                # by 5s (as a buffer).
                if abs(age_of_reading) > (cfg.fresh_secs - cfg.poll_secs - 5.0):
                    log.info('Ignoring reading from %s:%d--age: %d seconds.' % (
                        source.hostname, source.port, age_of_reading))
                    continue
                concentrations = Concentrations(
                    timestamp        = reading_ts,
                    pm1_0            = to_float(record['pm1_0_atm']),
                    pm10_0           = to_float(record['pm10_0_atm']),
                    pm2_5_cf_1       = to_float(record['pm2_5_cf_1']),
                    pm2_5_cf_1_b     = None, # If there is a second sensor, this will be updated below.
                    current_temp_f   = to_int(record['current_temp_f']),
                    current_humidity = to_int(record['current_humidity']),
                )
                # If there is a 'b' sensor, add it in and average the readings.
                # Each b channel is taken only if that field is actually there:
                # populate_record copies the _b fields one by one, and this runs
                # on the main thread at startup, where a KeyError would stop
                # weewxd from starting.
                log.debug('get_concentrations: concentrations BEFORE averaging in b reading: %s' % concentrations)
                if 'pm1_0_atm_b' in record:
                    concentrations.pm1_0        = (concentrations.pm1_0  + to_float(record['pm1_0_atm_b'])) / 2.0
                if 'pm2_5_cf_1_b' in record:
                    concentrations.pm2_5_cf_1_b = to_float(record['pm2_5_cf_1_b'])
                if 'pm10_0_atm_b' in record:
                    concentrations.pm10_0       = (concentrations.pm10_0 + to_float(record['pm10_0_atm_b'])) / 2.0
                log.debug('get_concentrations: concentrations: %s' % concentrations)
                return concentrations
    log.error('Could not get concentrations from any source.')
    return None

def check_type(j: Dict[str, Any], t, names: List[str]) -> Tuple[bool, str]:
    """Check that each named field in j is an instance of t.  JSON parses
    whole numbers as int, so int is also acceptable where float is expected.
    bool is never acceptable (JSON true/false parse as bool, a subclass of
    int).  Nor is NaN or Infinity, or an int too large for a float, all of
    which Python's JSON parser accepts: every numeric field here reaches
    float arithmetic (the EPA correction, the A/B comparison, the AQI), and
    each of those raises or poisons it."""
    acceptable: Tuple[type, ...] = (float, int) if t is float else (t,)
    try:
        for name in names:
            x = j[name]
            if isinstance(x, bool) or not isinstance(x, acceptable):
                return False, '%s is not an instance of %s: %s' % (name, t, j[name])
            if isinstance(x, float) and not math.isfinite(x):
                return False, '%s is not a finite number: %s' % (name, x)
            if isinstance(x, int):
                try:
                    float(x)
                except OverflowError:
                    # Not printed: it can run to thousands of digits.
                    return False, '%s is too large for a float' % name
        return True, ''
    except KeyError as e:
        return False, 'check_type: could not find key: %s' % e
    except Exception as e:
        reraise_if_terminate(e)
        return False, 'check_type: exception: %s' % e

# A concentration above this is not a reading.  Real ones top out in the low
# thousands of ug/m^3, even in wildfire smoke, and anything this size or
# smaller computes safely; a finite value much larger overflows the EPA
# correction (it squares the concentration) and so the AQI.  Nor is a
# negative concentration a reading: the sensor cannot count fewer than no
# particles, and a negative pm1_0 or pm10_0 would be stored as it came.
PM_CEILING = 1_000_000.0
PM_FIELDS = ['pm1_0_cf_1', 'pm1_0_atm', 'pm2_5_cf_1', 'pm2_5_atm', 'pm10_0_cf_1', 'pm10_0_atm']
# Every float a sensor channel reports: the concentrations and two particle
# counts.  Channel B's carry a _b suffix.
CHANNEL_FLOAT_FIELDS = ['pm1_0_cf_1', 'pm1_0_atm', 'p_0_3_um', 'pm2_5_cf_1',
                        'pm2_5_atm', 'p_0_5_um', 'pm10_0_cf_1', 'pm10_0_atm']
# The concentrations the two sensors must agree on: the three cf_1 fields
# first, in the order they have always been checked, then the atm fields
# that pm1_0 and pm10_0 are averaged from.
AGREEMENT_FIELDS = ['pm2_5_cf_1', 'pm1_0_cf_1', 'pm10_0_cf_1',
                    'pm2_5_atm', 'pm1_0_atm', 'pm10_0_atm']

def check_pm_range(j: Dict[str, Any], names: List[str]) -> Tuple[bool, str]:
    """Check that each named concentration in j is from 0 to PM_CEILING.
    Run after check_type, so each is already a finite number."""
    for name in names:
        if j[name] < 0:
            return False, '%s is negative: %s' % (name, j[name])
        if j[name] > PM_CEILING:
            return False, '%s is above %d: %s' % (name, PM_CEILING, j[name])
    return True, ''

def exhibits_twenty_fold_delta(val_1: float, val_2: float) -> bool:
    # If either value is zero, skip this check.
    if val_1 == 0.0 or val_2 == 0.0:
        return False
    twenty_fold_diff = (val_1 * 20.0) < val_2 or (val_2 * 20.0) < val_1
    if twenty_fold_diff:
        # The twenty_fold_diff could be because 1 reading is close to zero.
        # As such, return False if the delta between the readings is < 10.0
        if abs(val_1 - val_2) < 10.0:
            return False
    return twenty_fold_diff

def is_sane(j: Dict[str, Any]) -> Tuple[bool, str]:
    if 'DateTime' not in j:
        return False, 'DateTime not found in: %r' % j
    if not isinstance(j['DateTime'], str):
        return False, 'DateTime is not a string: %r' % j['DateTime']
    try:
        datetime_from_reading(j['DateTime'])
    except ParserError:
        return False, 'DateTime is not an instance of datetime: %s' % j['DateTime']

    # A sensor whose BME280 has failed (or was never fitted) reports none of the
    # environmental fields at all.  Say so plainly: the bare missing-key reason
    # below sends users looking for a bug in this extension rather than at the
    # sensor.  hardwarediscovered names the chips the sensor did find.
    env_fields = ['current_temp_f','current_humidity','current_dewpoint_f','pressure']
    if not any(field in j for field in env_fields):
        return False, ('sensor reported no temperature, humidity, dewpoint or pressure'
            ' (has the BME280 failed?); hardwarediscovered: %s' % j.get(
            'hardwarediscovered', '<not reported>'))

    ok, reason = check_type(j, int, ['current_temp_f','current_humidity','current_dewpoint_f'])
    if not ok:
        return False, reason
    # Relative humidity feeds the EPA correction, and one outside 0-100 is not
    # a reading: a huge one drives the corrected pm2_5 to 0, which would be
    # stored as a real, clean-air value.
    if not 0 <= j['current_humidity'] <= 100:
        return False, 'current_humidity is outside 0 to 100: %s' % j['current_humidity']

    ok, reason = check_type(j, float, ['pressure'])
    if not ok:
        return False, reason

    # Sensor A
    ok, reason = check_type(j, float, CHANNEL_FLOAT_FIELDS)
    if not ok:
        return False, reason
    ok, reason = check_type(j, int, ['pm2.5_aqi'])
    if not ok:
        return False, reason
    ok, reason = check_pm_range(j, PM_FIELDS)
    if not ok:
        return False, reason

    # Sensor B.  What uses channel B takes each _b field that is there, with
    # or without pm2.5_aqi_b (get_concentrations and the archive-record
    # builder both do), so each _b field present is checked on its own.
    ok, reason = check_type(j, float, [name + '_b' for name in CHANNEL_FLOAT_FIELDS if name + '_b' in j])
    if not ok:
        return False, reason
    ok, reason = check_pm_range(j, [name + '_b' for name in PM_FIELDS if name + '_b' in j])
    if not ok:
        return False, reason
    # The sensors must agree on every concentration both report, again with
    # or without pm2.5_aqi_b: a channel B far from channel A would otherwise
    # be averaged into the stored value.
    for name in AGREEMENT_FIELDS:
        if name + '_b' in j and exhibits_twenty_fold_delta(j[name], j[name + '_b']):
            return False, 'Sensors disagree wildly for %s (%f, %f)' % (name, j[name], j[name + '_b'])
    # A sensor that reports a second channel (pm2.5_aqi_b) must report all of
    # it.  Its values were checked above; here, only that each is there.
    if 'pm2.5_aqi_b' in j:
        for name in CHANNEL_FLOAT_FIELDS:
            if name + '_b' not in j:
                return False, 'check_type: could not find key: %r' % (name + '_b')
        ok, reason = check_type(j, int, ['pm2.5_aqi_b'])
        if not ok:
            return False, reason

    return True, ''

def resolve_hostname(hostname):
    """The IPv4 address hostname resolves to; an address literal comes back
    unchanged.  Raises socket.gaierror when the name does not resolve."""
    return socket.gethostbyname(hostname)

def collect_data(hostname, port, timeout, proxy = False):
    try:
        # A sensor is fetched by IP, resolved on every read: one that has lost
        # its WAN drops into setup mode and redirects a request addressed by
        # name to its own PurpleAir-xxxx.lan name, which nothing here resolves.
        address = hostname if proxy else resolve_hostname(hostname)
        url = 'http://%s:%s/json' % (address, port)
        # fetch data
        log.debug('collect_data: fetching from url: %s, timeout: %d' % (url, timeout))
        r = requests.get(url=url, timeout=timeout)
        r.raise_for_status()
        log.debug('collect_data: %s returned %r' % (hostname, r))
        # convert to json
        j = r.json()
        log.debug('collect_data: json returned from %s is: %r' % (hostname, j))
        # Check for sanity
        sane, reason = is_sane(j)
        if not sane:
            log.warning('purpleair reading from %s not sane, %s: %s' % (hostname, reason, j))
            return None
        time_of_reading = datetime_from_reading(j['DateTime'])
    except Exception as e:
        reraise_if_terminate(e)
        log.info('collect_data: Attempt to fetch from: %s failed: %s.' % (hostname, e))
        return None

    # create a record
    log.debug('Successful read from %s.' % hostname)
    return populate_record(time_of_reading.timestamp(), j)

def populate_record(ts, j):
    record = dict()
    record['dateTime'] = ts
    record['usUnits'] = weewx.US

    # put items into record
    missed = []

    def get_and_update_missed(key):
        if key in j:
            return j[key]
        else:
            missed.append(key)
            return None

    record['current_temp_f'] = get_and_update_missed('current_temp_f')
    record['current_humidity'] = get_and_update_missed('current_humidity')
    record['current_dewpoint_f'] = get_and_update_missed('current_dewpoint_f')

    pressure = get_and_update_missed('pressure')
    if pressure is not None:
        # convert pressure from mbar to US units.
        # FIXME: is there a cleaner way to do this
        pressure, units, group = weewx.units.convertStd((pressure, 'mbar', 'group_pressure'), weewx.US)
        record['purple_pressure'] = pressure

    if missed:
        log.info("Sensor didn't report field(s): %s" % ','.join(missed))

    # for each concentration counter, grab A, B and the average of the A and B channels and push into the record
    for key in ['pm1_0_cf_1', 'pm1_0_atm', 'pm2_5_cf_1', 'pm2_5_atm', 'pm10_0_cf_1', 'pm10_0_atm']:
        record[key] = j[key]
        key_b = key + '_b'
        if key_b in j.keys():
            record[key_b] = j[key_b]
            record[key + '_avg'] = (j[key] + j[key_b]) / 2.0

    return record

def concentrations_from_archive_record(record: Dict[str, Any]) -> Concentrations:
    """Concentrations for one purple-proxy ARCHIVE record (as returned by
    populate_record).  The same A/B treatment get_concentrations applies to a
    live reading: pm1_0 and pm10_0 are the atm values, averaged across the two
    sensors when a b channel is present, and pm2_5 is left as the raw cf_1
    pair for compute_pm_values to correct.  Kept separate from
    get_concentrations, which fetches and freshness-checks a LIVE reading;
    change one and look at the other."""
    concentrations = Concentrations(
        timestamp        = to_int(record['dateTime']),
        pm1_0            = to_float(record['pm1_0_atm']),
        pm10_0           = to_float(record['pm10_0_atm']),
        pm2_5_cf_1       = to_float(record['pm2_5_cf_1']),
        pm2_5_cf_1_b     = None, # If there is a second sensor, this will be updated below.
        current_temp_f   = to_int(record['current_temp_f']),
        current_humidity = to_int(record['current_humidity']),
    )
    # Each b channel is taken only if that field is actually there.  is_sane
    # checks every _b field present, but a record can carry one _b field and
    # not another and still be judged sane; this runs on the main thread,
    # where a KeyError would stop weewxd.
    if 'pm1_0_atm_b' in record:
        concentrations.pm1_0        = (concentrations.pm1_0  + to_float(record['pm1_0_atm_b'])) / 2.0
    if 'pm2_5_cf_1_b' in record:
        concentrations.pm2_5_cf_1_b = to_float(record['pm2_5_cf_1_b'])
    if 'pm10_0_atm_b' in record:
        concentrations.pm10_0       = (concentrations.pm10_0 + to_float(record['pm10_0_atm_b'])) / 2.0
    return concentrations

def fetch_proxy_archive_records(source: Source, since_ts: int, max_ts: int) -> Optional[List[Dict[str, Any]]]:
    """Ask a purple-proxy for the archive records it holds for (since_ts,
    max_ts].  purple-proxy's since_ts is exclusive and its max_ts inclusive,
    which is exactly a WeeWX archive period.

    Honors the source's configured timeout, which for a proxy is short by
    design (see install.py): the proxy answers this out of its own sqlite
    database in milliseconds, and this runs on the main thread once per
    archive record.

    Returns None if the proxy could not be asked, otherwise the sane records
    it returned -- possibly an empty list.  A proxy writes a period's record
    on its first poll at or past the boundary, and its polls are clock
    aligned (`service.py:285-290`), so it normally has the record a second or
    two after the boundary -- ahead of WeeWX, which archives the period at
    archive_delay.  An empty answer for the period that just closed means a
    proxy running with a poll-freq-offset, or one that was down."""
    url = 'http://%s:%s/fetch-archive-records?since_ts=%d,max_ts=%d' % (
        source.hostname, source.port, since_ts, max_ts)
    try:
        log.debug('fetch_proxy_archive_records: fetching from url: %s, timeout: %d' % (url, source.timeout))
        r = requests.get(url=url, timeout=source.timeout)
        r.raise_for_status()
        j = r.json()
        if not isinstance(j, list):
            log.info('fetch_proxy_archive_records: %s returned %r, expected a list of records.' % (
                source.hostname, j))
            return None
        # Parsing stays inside the try: this runs on the main thread, where
        # anything that escapes takes weewxd down with it.  A [[ProxyN]] port
        # pointed at some other service can return well-formed json that is
        # nothing like a list of readings.
        records: List[Dict[str, Any]] = []
        for reading in j:
            if not isinstance(reading, dict):
                log.info('fetch_proxy_archive_records: %s returned %r, expected a reading.' % (
                    source.hostname, reading))
                return None
            sane, reason = is_sane(reading)
            if not sane:
                log.warning('purpleair archive record from %s not sane, %s: %s' % (source.hostname, reason, reading))
                continue
            records.append(populate_record(datetime_from_reading(reading['DateTime']).timestamp(), reading))
    except Exception as e:
        reraise_if_terminate(e)
        log.info('fetch_proxy_archive_records: Attempt to fetch from: %s failed: %s.' % (source.hostname, e))
        return None
    return records

def average_pm_values(records: List[Dict[str, Any]]) -> Dict[str, float]:
    """Average the pm values of the proxy archive records covering one WeeWX
    archive period.  Each record is corrected before it is averaged, so the
    result is the average of corrected values -- what the accumulator would
    have arrived at from loop packets."""
    sums  : Dict[str, float] = {}
    counts: Dict[str, int]   = {}
    for record in records:
        for obs, value in compute_pm_values(concentrations_from_archive_record(record)).items():
            sums[obs]   = sums.get(obs, 0.0) + value
            counts[obs] = counts.get(obs, 0) + 1
    return {obs: sums[obs] / counts[obs] for obs in sums}

class Purple(StdService):
    """Collect Purple Air air quality measurements."""

    def __init__(self, engine, config_dict):
        super(Purple, self).__init__(engine, config_dict)
        log.info("Service version is %s." % WEEWX_PURPLE_VERSION)

        # Set by shutDown() to end the poller.  Made before anything here
        # can return early, so shutDown() always has it.  One per service: after
        # some errors weewxd builds a new engine, and so a new Purple, without
        # restarting, and the old one's stop must not reach the new one.
        self.stop_polling = threading.Event()

        self.engine = engine
        self.config_dict = config_dict.get('Purple', {})
        # When the readings went stale, or None while they are fresh.
        self.stale_since: Optional[float] = None

        # Archive periods this extension put pm data into, per observation.
        # An archive record carries no proof of its own: under hardware record
        # generation the accumulator's values are grafted on AFTER this
        # service's handler runs, so a missing pm field says nothing about
        # whether the accumulator is empty.  What this extension injected does
        # say so, and only this extension knows it.  Main thread only.
        # The interval WeeWX actually archives on, decided the way the engine
        # decides it (engine.py:544, 566-580): under SOFTWARE record generation
        # weewx.conf's value is used and the console is ignored; under HARDWARE
        # the console's is used -- differing from weewx.conf only earns a log
        # message -- unless the driver cannot report one.
        archive_dict = config_dict.get('StdArchive', {})
        configured_interval = to_int(archive_dict.get('archive_interval', 300))
        if archive_dict.get('record_generation', 'hardware').lower() == 'hardware':
            try:
                self.archive_interval = to_int(engine.console.archive_interval)
            except (AttributeError, NotImplementedError):
                self.archive_interval = configured_interval
            # A driver that answers None would otherwise stop weewx from
            # starting, with a traceback pointing at this extension.
            if not self.archive_interval:
                self.archive_interval = configured_interval
        else:
            self.archive_interval = configured_interval
        self.injections: Dict[str, List[float]] = {obs: [] for obs in PM_OBS}
        # Two archive intervals is plenty to answer for the period that just
        # closed, and bounds the list.
        self.injection_retention_secs = 2 * self.archive_interval
        # A proxy that could not be reached is not asked again until this
        # time.  A startup catchup delivers its records back to back: without
        # this, an unreachable proxy would cost its whole timeout PER RECORD.
        # If it is down, it is down.
        self.proxy_retry_after: Dict[str, float] = {}

        poll_secs  = to_int(self.config_dict.get('poll_secs', 15))
        fresh_secs = max(120, 3 * poll_secs)

        self.cfg = Configuration(
            lock             = threading.Lock(),
            concentrations   = None,
            poll_secs        = poll_secs,
            fresh_secs       = fresh_secs,
            sources          = Purple.configure_sources(self.config_dict))

        log.info('poll_secs : %d' % self.cfg.poll_secs)
        log.info('fresh_secs: %d' % self.cfg.fresh_secs)
        log.info('archive_interval: %d' % self.archive_interval)
        source_count = 0
        for source in self.cfg.sources:
            if source.enable:
                source_count += 1
                log.info(
                    'Source %d for PurpleAir readings: %s %s:%s, proxy: %s, timeout: %d' % (
                    source_count, 'purple-proxy' if source.is_proxy else 'sensor',
                    source.hostname, source.port, source.is_proxy, source.timeout))
        if source_count == 0:
            log.error('No sources configured for purple extension.  Purple extension is inoperable.')
        else:
            # Once per process: after some errors weewxd builds a new engine,
            # and with it a new Purple, without restarting, while both
            # registries are module globals that outlive the engine.  A second
            # registration would only stack another AQI ahead of the first.
            if not any(isinstance(xtype, AQI) for xtype in weewx.xtypes.xtypes):
                weewx.xtypes.xtypes.insert(0, AQI())
                AQI.register_accumulator_extractors()

            with self.cfg.lock:
                self.cfg.concentrations = get_concentrations(self.cfg)

            # Start a thread to query proxies and make aqi available to loopdata
            dp: DevicePoller = DevicePoller(self.cfg, self.stop_polling)
            t: threading.Thread = threading.Thread(target=dp.poll_device, name='Purple', daemon=True)
            t.start()

            self.bind(weewx.NEW_LOOP_PACKET, self.new_loop_packet)

            # Backfilling an archive period this extension contributed nothing
            # to means asking a proxy for its archive history.  A direct sensor
            # keeps no history, so with no proxy configured there is nothing to
            # ask and the handler is not bound at all -- no fetches, no log
            # messages, nothing.
            if any(source.enable and source.is_proxy for source in self.cfg.sources):
                self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)

    def shutDown(self):
        """Called by the engine as it shuts down, which is not always weewxd
        stopping: after a recoverable error weewxd builds a new engine in the
        same process.  A poller left running then polls beside its
        replacement, one more for every restart.

        Does not wait for the poller: a poll in hand finishes, touching nothing
        but this service's own cfg, and no other follows it."""
        self.stop_polling.set()
        log.info('Asked the poller to stop.')

    def new_loop_packet(self, event):
        log.debug('new_loop_packet(%s)' % event)
        with self.cfg.lock:
            log.debug('new_loop_packet: self.cfg.concentrations: %s' % self.cfg.concentrations)
            if self.cfg.concentrations is not None and \
                    self.cfg.concentrations.timestamp is not None and \
                    self.cfg.concentrations.timestamp + self.cfg.fresh_secs >= time.time():
                if self.stale_since is not None:
                    log.info('Fresh concentrations available again after %s.'
                             % outage_length(self.stale_since, time.time()))
                    self.stale_since = None
                log.debug('Time of reading being inserted: %s' % timestamp_to_string(self.cfg.concentrations.timestamp))
                # Insert pm1_0, pm2_5, pm10_0, aqi and aqic into loop packet.
                values = compute_pm_values(self.cfg.concentrations)
                if 'pm1_0' in values:
                    event.packet['pm1_0'] = values['pm1_0']
                    log.debug('Inserted packet[pm1_0]: %f into packet.' % event.packet['pm1_0'])
                if 'pm2_5' in values:
                    event.packet['pm2_5'] = values['pm2_5']
                    log.debug('Inserted packet[pm2_5]: %f into packet.' % event.packet['pm2_5'])
                if 'pm10_0' in values:
                    event.packet['pm10_0'] = values['pm10_0']
                    log.debug('Inserted packet[pm10_0]: %f into packet.' % event.packet['pm10_0'])
                self.record_injections(event.packet, values)
                if 'pm2_5' in event.packet:
                    event.packet['pm2_5_aqi'] = AQI.compute_pm2_5_aqi(event.packet['pm2_5'])
                if 'pm2_5_aqi' in event.packet:
                    event.packet['pm2_5_aqi_color'] = AQI.compute_pm2_5_aqi_color(event.packet['pm2_5_aqi'])
            else:
                # Log at error level once per outage, not once per loop
                # packet; the line when it ends says how long it lasted.
                if self.stale_since is None:
                    log.error('Found no fresh concentrations to insert.')
                    self.stale_since = time.time()
                else:
                    log.debug('Found no fresh concentrations to insert.')

    def record_injections(self, packet: Dict[str, Any], values: Dict[str, float]) -> None:
        """Remember, per observation, that this extension put a value in a loop
        packet -- this is what new_archive_record consults to tell a period the
        accumulator has data for from one it has nothing for.  Main thread
        only, so no lock is taken."""
        ts = to_float(packet.get('dateTime', time.time()))
        for obs in values:
            self.injections[obs].append(ts)
        cutoff = ts - self.injection_retention_secs
        for obs in self.injections:
            self.injections[obs] = [t for t in self.injections[obs] if t >= cutoff]

    def injected_in(self, obs: str, start_ts: float, end_ts: float) -> bool:
        """Did this extension put obs into a loop packet in (start_ts, end_ts]?
        If it did, the accumulator holds that period's samples and nothing
        needs backfilling."""
        return any(start_ts < ts <= end_ts for ts in self.injections[obs])

    def new_archive_record(self, event):
        """Fill in pm observations for an archive period this extension
        contributed nothing to -- the periods WeeWX was down for, handed over
        by the logger at startup catchup.  Bound only when a proxy source is
        configured.

        Runs on the main thread, in the data_services slot, so the record can
        still be altered: StdArchive stores it (and, for hardware records,
        grafts the accumulator's values onto the fields still missing) only
        after every data service has seen it.  Whatever is set here therefore
        survives -- which is also why a value is only ever set for a period
        this extension injected nothing into."""
        record = event.record
        end_ts = to_int(record['dateTime'])
        # The record's own interval, not the configured archive interval: on a
        # long catchup a logger's records need not fall on archive boundaries.
        # `or 0`, not a get() default: a record read back out of a database can
        # carry interval as NULL, which a default for an absent key never sees,
        # and to_float(None) is None.  The TypeError that would follow is ahead
        # of the try below and would take weewxd down.
        # to_float and not to_int: under software record generation WeeWX sets
        # interval to archive_interval / 60, which is fractional for an archive
        # interval that is not a whole number of minutes -- 90 seconds arrives
        # as 1.5, and truncating it would ask the proxy for a 60 second window
        # on a 90 second period.  round() puts it back to an int, which
        # backfill_values and the proxy URL's %d both want, and absorbs the
        # float error that would otherwise turn 100 seconds into 99.
        interval_secs = round(to_float(record.get('interval') or 0) * 60)
        if interval_secs <= 0:
            interval_secs = self.archive_interval
        start_ts = end_ts - interval_secs

        # Test for None, not just for absence.  Under software record
        # generation the accumulator has already had its say by the time this
        # runs, and it writes None for a type it holds with no usable values.
        needed = [obs for obs in PM_OBS if record.get(obs) is None
                  and not self.injected_in(obs, start_ts, end_ts)]
        if not needed:
            return

        # Main thread: an exception escaping here goes up through
        # dispatchEvent and stops weewxd.  Nothing about filling in an old
        # record is worth that.
        try:
            values = self.backfill_values(start_ts, end_ts)
        except Exception as e:
            reraise_if_terminate(e)
            log.error('Could not fill %s in archive record %s: %s' % (
                ', '.join(needed), timestamp_to_string(end_ts), e))
            return
        filled = [obs for obs in needed if obs in values]
        for obs in filled:
            record[obs] = values[obs]
        if filled:
            log.info('Backfilled %s into archive record %s.' % (
                ', '.join(filled), timestamp_to_string(end_ts)))
        else:
            log.info('No proxy data with which to fill %s in archive record %s.' % (
                ', '.join(needed), timestamp_to_string(end_ts)))

    def backfill_values(self, start_ts: int, end_ts: int) -> Dict[str, float]:
        """The pm values for the period (start_ts, end_ts], from the first
        enabled proxy that holds archive records covering it.

        A proxy normally holds the period that just closed -- its polls are
        clock aligned, so one lands on the boundary and the record is written
        a second or two later, ahead of WeeWX's own archiving.  When none of
        them has it, fall back to the reading already in hand, but only when
        the period closed within the last two minutes -- the span a proxy's
        /json average describes.  That reading is usually a proxy's two minute
        average; when the proxies are failing it can be a sensor's single
        instantaneous sample, which is accepted for the same reason a partial
        period is: one loop packet's worth of data is what WeeWX would have
        stored for that period anyway.  Any period further back is a period this reading
        says nothing about: if no proxy holds an archive record for it, its pm
        columns stay empty.  That is the right answer, not a defeat."""
        now = time.time()
        for source in self.cfg.sources:
            if not source.enable or not source.is_proxy:
                continue
            key = '%s:%s' % (source.hostname, source.port)
            if now < self.proxy_retry_after.get(key, 0.0):
                continue
            records = fetch_proxy_archive_records(source, start_ts, end_ts)
            if records is None:
                # Unreachable.  Leave it alone until the next archive period:
                # every record in a catchup burst would otherwise wait out the
                # same timeout.
                self.proxy_retry_after[key] = now + self.archive_interval
                continue
            if records:
                return average_pm_values(records)
        if time.time() - end_ts < TWO_MINUTE_AVERAGE_SECS:
            with self.cfg.lock:
                concentrations = self.cfg.concentrations
                if concentrations is not None and concentrations.timestamp is not None \
                        and concentrations.timestamp + self.cfg.fresh_secs >= time.time():
                    return compute_pm_values(concentrations)
        return {}

    @staticmethod
    def configure_sources(config_dict):
        sources = []
        # Configure Proxies
        idx = 0
        while True:
            idx += 1
            try:
                source = Source(config_dict, 'Proxy%d' % idx, True)
                sources.append(source)
            except KeyError:
                break
        # Configure Sensors
        idx = 0
        while True:
            idx += 1
            try:
                source = Source(config_dict, 'Sensor%d' % idx, False)
                sources.append(source)
            except KeyError:
                break

        return sources

class DevicePoller:
    def __init__(self, cfg: Configuration, stop: threading.Event):
        self.cfg  = cfg
        self.stop = stop

    def poll_device(self) -> None:
        """Poll until self.stop is set.  The pause between polls is a wait on
        it, never a time.sleep, so a stop ends the thread at once."""
        log.debug('poll_device: start')
        while not self.stop.is_set():
            try:
                log.debug('poll_device: calling get_concentrations.')
                concentrations = get_concentrations(self.cfg)
            except Exception as e:
                log.error('poll_device exception: %s' % e)
                weeutil.logger.log_traceback(log.critical, "    ****  ")
                concentrations = None
            log.debug('poll_device: concentrations: %s' % concentrations)
            if concentrations is not None:
                with self.cfg.lock:
                    self.cfg.concentrations = concentrations
            log.debug('poll_device: Sleeping for %d seconds.' % self.cfg.poll_secs)
            if self.stop.wait(self.cfg.poll_secs):
                return

def past_spans(day, report_time, count, seconds):
    """The last `count` spans of exactly `seconds` each, oldest first, the
    newest ending at `report_time`, as TimespanBinders that answer the same
    tags $day does ($h.pm2_5.avg, $h.end).

    For a template's trailing-day strip:
        #from user.<this module> import past_spans
        #for $h in past_spans($day, $current.dateTime.raw, 24, 3600)
    The function name takes no $, like any other name a template imports.

    Not $span($hour_delta=24) with .series(aggregate_interval=3600): both
    step the station's wall clock (weeutil's archiveSpanSpan and
    intervalgen), so across a daylight-saving change the day runs 23 or 25
    hours, one bucket can run two, and inside the repeated hour the newest
    hour is dropped.  These spans are elapsed seconds, with no clock to
    step.

    `day` is used only for what it was built with -- database lookup,
    binding, formatter, converter and options -- so the spans format and
    convert exactly as $day does.  Spans outside the archive are left out by
    the rule WeeWX 5's ArchiveTable.get_series applies to its buckets: none
    that ends at or before the first record, none from the first that starts
    at or after the last, and none at all from an empty archive.  A young
    station therefore gets fewer than `count`.
    """
    manager = day.db_lookup(day.data_binding)
    first_ts = manager.first_timestamp
    last_ts = manager.last_timestamp
    if first_ts is None or last_ts is None:
        return []
    spans = []
    for back in range(count, 0, -1):
        start = report_time - back * seconds
        stop = start + seconds
        if stop <= first_ts:
            continue
        if start >= last_ts:
            break
        spans.append(weewx.tags.TimespanBinder(
            weeutil.weeutil.TimeSpan(start, stop), day.db_lookup, day.data_binding,
            'day', day.formatter, day.converter, **day.option_dict))
    return spans

class AQI(weewx.xtypes.XType):
    """
    AQI XType which computes the AQI (air quality index) from
    the pm2_5 value.
    """

    def __init__(self):
        pass

    @staticmethod
    def register_accumulator_extractors() -> None:
        """Tell the accumulator not to extract the loop-injected AQI fields
        into archive records.  new_loop_packet computes AQI per loop packet
        under the same names this xtype serves; without this, WeeWX's default
        avg extractor would fold a meaningless averaged AQI into the archive
        record, and $current would use it instead of the xtype during
        real-time report generation.  extractor = noop drops the fields so
        lookups fall through to the xtype -- the same pattern WeeWX's own
        defaults use for windSpeed.  A user's [Accumulator] section takes
        precedence over these entries."""
        weewx.accum.accum_dict.extend({
            'pm2_5_aqi'      : {'extractor': 'noop'},
            'pm2_5_aqi_color': {'extractor': 'noop'},
        })

    agg_sql_dict = {
        'avg': "SELECT AVG(pm2_5), MIN(usUnits) FROM %(table_name)s "
               "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL",
        'count': "SELECT COUNT(dateTime), MIN(usUnits) FROM %(table_name)s "
                 "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL",
        'first': "SELECT pm2_5, usUnits FROM %(table_name)s "
                 "WHERE dateTime = (SELECT MIN(dateTime) FROM %(table_name)s "
                 "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL)",
        'last': "SELECT pm2_5, usUnits FROM %(table_name)s "
                "WHERE dateTime = (SELECT MAX(dateTime) FROM %(table_name)s "
                "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL)",
        'min': "SELECT pm2_5, usUnits FROM %(table_name)s "
               "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL "
               "ORDER BY pm2_5 ASC LIMIT 1;",
        'max': "SELECT pm2_5, usUnits FROM %(table_name)s "
               "WHERE dateTime > %(start)s AND dateTime <= %(stop)s AND pm2_5 IS NOT NULL "
               "ORDER BY pm2_5 DESC LIMIT 1;",
    }

    day_boundary_avg_min_max_sql_dict = {
        'usUnits': "SELECT usUnits from %(table_name)s ORDER BY dateTime DESC LIMIT 1;",
        'avg'    : "SELECT sum(wsum) / sum(sumtime) FROM %(table_name)s%(pm2_5_summary_suffix)s "
                   "WHERE dateTime >= %(start)s AND dateTime < %(stop)s ",
        # MIN(min), not ORDER BY min ASC LIMIT 1: a day whose records all
        # have a NULL pm2_5 leaves a summary row whose min is NULL, and NULL
        # sorts first ascending, so the ordered min query answered None for
        # the whole span.  MIN skips NULLs.  (The descending max query sorted
        # NULL last and was right; MAX(max) is for symmetry.)
        'min'    : "SELECT MIN(min) FROM %(table_name)s%(pm2_5_summary_suffix)s "
                   "WHERE dateTime >= %(start)s AND dateTime < %(stop)s;",
        'max'    : "SELECT MAX(max) FROM %(table_name)s%(pm2_5_summary_suffix)s "
                   "WHERE dateTime >= %(start)s AND dateTime < %(stop)s;",
    }

    @staticmethod
    def compute_pm2_5_aqi(pm2_5):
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
        # Concentrations above 325.4 map to AQI values above 500, continuing
        # on the Hazardous slope (TAD breakpoint-table footnote 4 and the
        # "AQI values above 500" FAQ).  There is no upper cap.

        # The EPA standard for AQI says to truncate PM2.5 to one decimal place.
        # See https://www3.epa.gov/airnow/aqi-technical-assistance-document-sept2018.pdf
        x = math.trunc(pm2_5 * 10) / 10

        if x <= 9.0: # Good
            aqi = round(x / 9.0 * 50)
        elif x <= 35.4: # Moderate
            aqi = round((x - 9.1) / 26.3 * 49.0 + 51.0)
        elif x <= 55.4: # Unhealthy for sensitive groups
            aqi = round((x - 35.5) / 19.9 * 49.0 + 101.0)
        elif x <= 125.4: # Unhealthy
            aqi = round((x - 55.5) / 69.9 * 49.0 + 151.0)
        elif x <= 225.4: # Very Unhealthy
            aqi = round((x - 125.5) / 99.9 * 99.0 + 201.0)
        else: # Hazardous
            aqi = round((x - 225.5) / 99.9 * 199.0 + 301.0)

        # A negative pm2_5 (only possible if a bogus value reached the
        # database by some other means) must not map below zero.
        return max(0, aqi)

    @staticmethod
    def compute_pm2_5_aqi_color(pm2_5_aqi):
        if pm2_5_aqi <= 50:
            return 228 << 8                      # Green
        elif pm2_5_aqi <= 100:
            return (255 << 16) + (255 << 8)      # Yellow
        elif pm2_5_aqi <=  150:
            return (255 << 16) + (126 << 8)      # Orange
        elif pm2_5_aqi <= 200:
            return 255 << 16                     # Red
        elif pm2_5_aqi <= 300:
            return (143 << 16) + (63 << 8) + 151 # Purple
        else:
            return (126 << 16) + 35              # Maroon

    @staticmethod
    def compute_pm2_5_us_epa_correction(pm2_5_cf_1: float, pm2_5_cf_1_b: float, current_humidity: int, current_temp_f: int) -> float:
        # 2021 EPA Correction
        # Low Concentration PAcf_1 ≤ 343 μg m-3  : PM2.5 = 0.52 x PAcf_1 - 0.086 x RH + 5.75
        # High Concentration PAcf_1 > 343 μg m-3 : PM2.5 = 0.46 x PAcf_1 + 3.93 x 10**-4 x PAcf_1**2 + 2.97
        #
        avg_cf_1 = (pm2_5_cf_1 + pm2_5_cf_1_b) / 2.0
        if avg_cf_1 <= 343.0:
            val = 0.52 * avg_cf_1 - 0.086 * current_humidity + 5.75
        else:
            val = 0.46 * avg_cf_1 + 3.93 * 10**-4 * avg_cf_1 ** 2 + 2.97

        return val if val >= 0.0 else 0.0

    @staticmethod
    def get_scalar(obs_type, record, db_manager=None, **option_dict):
        # The type check comes first: at the front of the chain, every
        # scalar lookup on the station passes through here.
        if obs_type not in [ 'pm2_5_aqi', 'pm2_5_aqi_color' ]:
            raise weewx.UnknownType(obs_type)
        log.debug('get_scalar(%s)' % obs_type)
        if record is None:
            log.debug('get_scalar called where record is None.')
            raise weewx.CannotCalculate(obs_type)
        if 'pm2_5' not in record:
            # Returning CannotCalculate causes exception in ImageGenerator, return UnknownType instead.
            # ERROR weewx.reportengine: Caught unrecoverable exception in generator 'weewx.imagegenerator.ImageGenerator'
            log.debug('get_scalar called where record does not contain pm2_5.')
            raise weewx.UnknownType(obs_type)
        if record['pm2_5'] is None:
            # Returning CannotCalculate causes exception in ImageGenerator, return UnknownType instead.
            # ERROR weewx.reportengine: Caught unrecoverable exception in generator 'weewx.imagegenerator.ImageGenerator'
            # A record can reach here with no pm2_5: a period no proxy could
            # answer for, or any catchup record at all on a station with no
            # proxy configured.
            log.debug('get_scalar called where record[pm2_5] is None.')
            raise weewx.UnknownType(obs_type)
        try:
            pm2_5 = record['pm2_5']
            if obs_type == 'pm2_5_aqi':
                value = AQI.compute_pm2_5_aqi(pm2_5)
            else: # pm2_5_aqi_color
                value = AQI.compute_pm2_5_aqi_color(AQI.compute_pm2_5_aqi(pm2_5))
            t, g = weewx.units.getStandardUnitType(record['usUnits'], obs_type)
            # Form the ValueTuple and return it:
            return weewx.units.ValueTuple(value, t, g)
        except KeyError:
            # Don't have everything we need. Raise an exception.
            raise weewx.CannotCalculate(obs_type)

    @staticmethod
    def get_series(obs_type, timespan, db_manager, aggregate_type=None, aggregate_interval=None,
                   **option_dict):
        """Get a series, possibly with aggregation.

        option_dict: what weewx.xtypes passes every xtype.  Without it in the
        signature, each call that carried options raised TypeError, and
        weewx.xtypes caught it and called again without them -- for every
        type, since this xtype is first in the chain.
        """

        if obs_type not in [ 'pm2_5_aqi', 'pm2_5_aqi_color' ]:
            raise weewx.UnknownType(obs_type)

        log.debug('get_series(%s, %s, %s, aggregate:%s, aggregate_interval:%s)' % (
            obs_type, timestamp_to_string(timespan.start), timestamp_to_string(
            timespan.stop), aggregate_type, aggregate_interval))

        #  Prepare the lists that will hold the final results.
        start_vec = list()
        stop_vec = list()
        data_vec = list()

        # Is aggregation requested?
        if aggregate_type:
            # Yes. Just use the regular series function, which calls
            # get_aggregate for each point.  WeeWX (since 5.6) takes pm2_5's
            # points from the archive table when they are shorter than a day,
            # so these must be too.  Left to its timespan alone, a point from midnight
            # to the last record (or from the first record to midnight) would
            # get the whole day's summary, peaks between records included,
            # and stand out as a spike.
            if (aggregate_interval is not None
                    and weeutil.weeutil.nominal_spans(aggregate_interval) < 24 * 3600):
                option_dict['pm2_5_archive_only'] = True
            return weewx.xtypes.ArchiveTable.get_series(obs_type, timespan, db_manager, aggregate_type,
                                           aggregate_interval, **option_dict)
        else:
            # No aggregation.
            sql_str = 'SELECT dateTime, usUnits, `interval`, pm2_5 FROM %s ' \
                      'WHERE dateTime >= ? AND dateTime <= ? AND pm2_5 IS NOT NULL' \
                      % db_manager.table_name
            std_unit_system = None

            for record in db_manager.genSql(sql_str, timespan):
                ts, unit_system, interval, pm2_5 = record
                if std_unit_system:
                    if std_unit_system != unit_system:
                        raise weewx.UnsupportedFeature(
                            "Unit type cannot change within a time interval.")
                else:
                    std_unit_system = unit_system

                if obs_type == 'pm2_5_aqi':
                    value = AQI.compute_pm2_5_aqi(pm2_5)
                else: # pm2_5_aqi_color
                    value = AQI.compute_pm2_5_aqi_color(AQI.compute_pm2_5_aqi(pm2_5))
                log.debug('get_series(%s): %s - %s - %s' % (obs_type,
                    timestamp_to_string(ts - interval * 60),
                    timestamp_to_string(ts), value))
                start_vec.append(ts - interval * 60)
                stop_vec.append(ts)
                data_vec.append(value)

            unit, unit_group = weewx.units.getStandardUnitType(std_unit_system, obs_type,
                                                               aggregate_type)

        return (ValueTuple(start_vec, 'unix_epoch', 'group_time'),
                ValueTuple(stop_vec, 'unix_epoch', 'group_time'),
                ValueTuple(data_vec, unit, unit_group))

    @staticmethod
    def can_use_day_summaries(timespan, db_manager) -> bool:
        """Whether pm2_5's daily summaries answer for exactly this timespan.
        The same test WeeWX applies to pm2_5 itself (DailySummaries in
        weewx/xtypes.py), so that an AQI and the pm2_5 beside it come from
        the same table.

        Each end must be a local midnight, or the matching end of the
        database: $alltime starts at the first archive record and stops at
        the report's time, normally the last record.  No record lies
        outside those two on their days, so the first and last days'
        summaries belong wholly to the span.  A span whose length merely
        happens to be a multiple of 24 hours (e.g., a trailing 24-hour
        window) must use the regular archive table.

        A database that keeps no daily summary for pm2_5 must use the
        archive table too."""
        if 'pm2_5' not in (getattr(db_manager, 'daykeys', None) or ()):
            return False
        return (timespan.start != timespan.stop
                and (weeutil.weeutil.isStartOfDay(timespan.start)
                     or timespan.start == db_manager.first_timestamp)
                and (weeutil.weeutil.isStartOfDay(timespan.stop)
                     or timespan.stop == db_manager.last_timestamp))

    @staticmethod
    def get_aggregate(obs_type, timespan, aggregate_type, db_manager, **option_dict):
        """Returns an aggregation of pm2_5_aqi over a timespan by using the daily
        summaries where they cover it (can_use_day_summaries), else the main
        archive table.

        obs_type: Must be 'pm2_5_aqi' or 'pm2_5_aqi_color'.

        timespan: An instance of weeutil.Timespan with the time period over which aggregation is to
        be done.

        aggregate_type: The type of aggregation to be done. For this function, must be 'avg',
        'count', 'first', 'last', 'min', or 'max'. Anything else will cause
        weewx.UnknownAggregation to be raised.  ('sum' is deliberately not
        supported: the AQI of summed concentrations is not a meaningful
        quantity.)

        db_manager: An instance of weewx.manager.Manager or subclass.

        option_dict: pm2_5_archive_only, set by get_series, keeps to the archive
        table whatever the timespan.  The rest are not used.

        returns: A ValueTuple containing the result.
        """
        if obs_type not in [ 'pm2_5_aqi', 'pm2_5_aqi_color' ]:
            raise weewx.UnknownType(obs_type)

        log.debug('get_aggregate(%s, %s, %s, aggregate:%s)' % (
            obs_type, timestamp_to_string(timespan.start),
            timestamp_to_string(timespan.stop), aggregate_type))

        aggregate_type = aggregate_type.lower()

        # Raise exception if we don't know about this type of aggregation
        if aggregate_type not in list(AQI.agg_sql_dict.keys()):
            raise weewx.UnknownAggregation(aggregate_type)

        # Form the interpolation dictionary
        interpolation_dict = {
            'start': timespan.start,
            'stop': timespan.stop,
            'table_name': db_manager.table_name,
            'pm2_5_summary_suffix': '_day_pm2_5'
        }

        on_day_boundary = (not option_dict.get('pm2_5_archive_only', False)
                           and AQI.can_use_day_summaries(timespan, db_manager))
        log.debug('day_boundary start: %r stop: %r on_day_boundary: %s' % (
            timespan.start, timespan.stop, on_day_boundary))
        if aggregate_type in list(AQI.day_boundary_avg_min_max_sql_dict.keys()) and on_day_boundary:
            # A summary row is stamped with its day's midnight, which is
            # before a start at the first archive record.
            interpolation_dict['start'] = weeutil.weeutil.startOfDay(timespan.start)
            select_stmt = AQI.day_boundary_avg_min_max_sql_dict[aggregate_type] % interpolation_dict
            select_usunits_stmt = AQI.day_boundary_avg_min_max_sql_dict['usUnits'] % interpolation_dict
            need_usUnits = True
        else:
            select_stmt = AQI.agg_sql_dict[aggregate_type] % interpolation_dict
            need_usUnits = False
        if need_usUnits:
            row = db_manager.getSql(select_usunits_stmt)
            if row:
                std_unit_system, = row
            else:
                std_unit_system = None
        row = db_manager.getSql(select_stmt)
        if row:
            if need_usUnits:
                value, = row
            else:
                value, std_unit_system = row
        else:
            value = None
            std_unit_system = None

        # A count is a count of records; every other aggregate is a pm2_5
        # concentration that must be converted to an AQI (or color).
        if value is not None and aggregate_type != 'count':
            if obs_type == 'pm2_5_aqi':
                value = AQI.compute_pm2_5_aqi(value)
            else: # pm2_5_aqi_color
                value = AQI.compute_pm2_5_aqi_color(AQI.compute_pm2_5_aqi(value))
        t, g = weewx.units.getStandardUnitType(std_unit_system, obs_type, aggregate_type)
        # Form the ValueTuple and return it:
        log.debug('get_aggregate(%s, %s, %s, aggregate:%s, select_stmt: %s, returning %s)' % (
            obs_type, timestamp_to_string(timespan.start), timestamp_to_string(timespan.stop),
            aggregate_type, select_stmt, value))
        return weewx.units.ValueTuple(value, t, g)

if __name__ == "__main__":
    usage = """%prog [options] [--help] [--debug]"""

    import weeutil.logger

    def main():
        import optparse
        parser = optparse.OptionParser(usage=usage)
        parser.add_option('--config', dest='cfgfn', type=str, metavar="FILE",
                          help="Use configuration file FILE. Default is /etc/weewx/weewx.conf or /home/weewx/weewx.conf")
        parser.add_option('--test-collector', dest='tc', action='store_true',
                          help='test the data collector')
        parser.add_option('--test-is-sane', dest='sane_test', action='store_true',
                          help='test the is_sane function')
        parser.add_option('--hostname', dest='hostname', action='store',
                          help='hostname to use with --test-collector')
        parser.add_option('--port', dest='port', action='store',
                          type=int, default=80,
                          help="port to use with --test-collector. Default is '80'")
        (options, args) = parser.parse_args()

        weeutil.logger.setup('purple', {})

        if options.tc:
            if not options.hostname:
                parser.error('--test-collector requires --hostname argument')
            test_collector(options.hostname, options.port)
        if options.sane_test:
            test_is_sane()

    def test_collector(hostname, port):
        while True:
            print(collect_data(hostname, port, 10))
            time.sleep(5)

    def test_is_sane():
        good_proxy = ('{"DateTime": "2020/03/20T17:16:00z", "current_temp_f": 61,'
            ' "current_humidity": 49, "current_dewpoint_f": 41, "pressure": 1024.255,'
            ' "pm1_0_cf_1": 2.39, "pm1_0_atm": 2.39, "p_0_3_um": 641.75,'
            ' "pm2_5_cf_1": 3.85, "pm2_5_atm": 3.85, "p_0_5_um": 179.98,'
            ' "pm10_0_cf_1": 5.17, "pm10_0_atm": 5.17, "pm2.5_aqi": 16,'
            ' "p25aqic": "rgb(8,229,0)", "pm1_0_cf_1_b": 1.86, "pm1_0_atm_b": 1.86,'
            ' "p_0_3_um_b": 544.5, "pm2_5_cf_1_b": 2.97, "pm2_5_atm_b": 2.97,'
            ' "p_0_5_um_b": 149.48, "pm10_0_cf_1_b": 3.41, "pm10_0_atm_b": 3.41,'
            ' "pm2.5_aqi_b": 12, "p25aqic_b": "rgb(4,228,0)"}')
        good_device = ('{"SensorId":"84:f3:eb:36:38:fe","DateTime":"2020/03/20T17:18:02z",'
            '"Geo":"PurpleAir-38fe","Mem":19176,"memfrag":15,"memfb":16360,"memcs":768,'
            '"Id":16220,"lat":37.431599,"lon":-122.111000,"Adc":0.03,"loggingrate":15,'
            '"place":"outside","version":"6.01","uptime":215685,"rssi":-59,"period":120,'
            '"httpsuccess":10842,"httpsends":10842,"hardwareversion":"2.0",'
            '"hardwarediscovered":"2.0+OPENLOG+NO-DISK+DS3231+BME280+PMSX003-B+PMSX003-A",'
            '"current_temp_f":61,"current_humidity":48,"current_dewpoint_f":41,'
            '"pressure":1024.30,"p25aqic_b":"rgb(4,228,0)","pm2.5_aqi_b":12,'
            '"pm1_0_cf_1_b":1.63,"p_0_3_um_b":556.21,"pm2_5_cf_1_b":2.95,'
            '"p_0_5_um_b":150.61,"pm10_0_cf_1_b":3.25,"p_1_0_um_b":22.58,'
            '"pm1_0_atm_b":1.63,"p_2_5_um_b":2.11,"pm2_5_atm_b":2.95,"p_5_0_um_b":0.46,'
            '"pm10_0_atm_b":3.25,"p_10_0_um_b":0.26,"p25aqic":"rgb(10,229,0)",'
            '"pm2.5_aqi":17,"pm1_0_cf_1":2.20,"p_0_3_um":637.30,"pm2_5_cf_1":4.02,'
            '"p_0_5_um":174.22,"pm10_0_cf_1":4.43,"p_1_0_um":28.53,"pm1_0_atm":2.20,'
            '"p_2_5_um":3.97,"pm2_5_atm":4.02,"p_5_0_um":0.50,"pm10_0_atm":4.43,'
            '"p_10_0_um":0.50,"pa_latency":338,"response":201,"response_date":1584724649,'
            '"latency":355,"key1_response":200,"key1_response_date":1584724642,'
            '"key1_count":81455,"ts_latency":805,"key2_response":200,'
            '"key2_response_date":1584724644,"key2_count":81455,"ts_s_latency":796,'
            '"key1_response_b":200,"key1_response_date_b":1584724645,"key1_count_b":81444,'
            '"ts_latency_b":772,"key2_response_b":200,"key2_response_date_b":1584724647,'
            '"key2_count_b":81446,"ts_s_latency_b":796,"wlstate":"Connected","status_0":2,'
            '"status_1":2,"status_2":2,"status_3":2,"status_4":2,"status_5":2,"status_6":2,'
            '"status_7":0,"status_8":2,"status_9":2,"ssid":"ella"}')
        bad_1 = ('{"SensorId":"84:f3:eb:36:38:fe","DateTime":"2020/03/18T05:23:59z",'
            ' "current_temp_f":53, "current_humidity":57, "current_dewpoint_f":38,'
            ' "pressure":1015.94, "pm1_0_cf_1":"nan", "pm1_0_atm":"nan", "p_0_3_um":"nan",'
            ' "pm2_5_cf_1":"nan", "pm2_5_atm":"nan", "p_0_5_um":"nan", "pm10_0_cf_1":"nan",'
            ' "pm10_0_atm":"nan", "pm2.5_aqi":"nan", "p25aqic":"rgb(0,255,255)",'
            ' "pm1_0_cf_1_b":"nan", "pm1_0_atm_b":"nan", "p_0_3_um_b":"nan",'
            ' "pm2_5_cf_1_b":"nan", "pm2_5_atm_b":"nan", "p_0_5_um_b":"nan",'
            ' "pm10_0_cf_1_b":"nan", "pm10_0_atm_b":"nan",'
            ' "pm2_5_aqi_b":"nan", "p25aqic_b":"rgb(0,255,255)"}')
        bad_2 = ('{"DateTime":"2020/03/20T16:01:38z","current_temp_f":54,'
            '"current_humidity":58,"current_dewpoint_f":39,"pressure":1022.78,'
            '"p25aqic_b":"rgb(19,230,0)","pm2.5_aqi_b":21,"pm1_0_cf_1_b":"nan",'
            '"p_0_3_um_b":701.02,"pm2_5_cf_1_b":5.15,"p_0_5_um_b":197.89,'
            '"pm10_0_cf_1_b":6.16,"p_1_0_um_b":35.84,"pm1_0_atm_b":3.11,'
            '"p_2_5_um_b":4.45,"pm2_5_atm_b":5.15,"p_5_0_um_b":1.24,'
            '"pm10_0_atm_b":6.16,"p_10_0_um_b":0.96,"p25aqic":"rgb(36,232,0)",'
            '"pm2.5_aqi":26,"pm1_0_cf_1":3.60,"p_0_3_um":873.50,'
            '"pm2_5_cf_1":6.13,"p_0_5_um":245.18,"pm10_0_cf_1":6.80,'
            '"p_1_0_um":37.50,"pm1_0_atm":3.60,"p_2_5_um":6.47,"pm2_5_atm":6.13,'
            '"p_5_0_um":0.77,"pm10_0_atm":6.80,"p_10_0_um":0.77}')
        j = json.loads(good_proxy)
        sane, _ = is_sane(j)
        assert(sane)
        j = json.loads(good_device)
        sane, _ = is_sane(j)
        assert(sane)
        j = json.loads(bad_1)
        sane, _ = is_sane(j)
        assert(not sane)
        j = json.loads(bad_2)
        sane, _ = is_sane(j)
        assert(not sane)

    main()
