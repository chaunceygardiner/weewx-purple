# weewx-purple change history

## 7.3.2 01/01/2027
- The polling thread now stops when WeeWX shuts its engine down.  After an
  error it can recover from, such as losing contact with the console, WeeWX
  starts a new engine without restarting itself.  The old polling thread ran on
  beside the new one, so each of these restarts added another, and each one
  asked the sensor or proxy for its readings.  How often the extension polls is
  unchanged.

## 7.3.1 01/01/2027
- The all-time minimum, maximum and average of `pm2_5_aqi` and
  `pm2_5_aqi_color` (`$alltime.pm2_5_aqi.max`) now agree with those of
  `pm2_5`.  They were taken from the archive records, while WeeWX takes
  `pm2_5`'s from the daily summaries, which also hold the highs and lows
  between records.  An all-time maximum AQI could therefore be far below the
  AQI of the all-time maximum PM2.5 shown beside it.  Days, weeks, months and
  years already agreed.  Expect the all-time maximum AQI to go up.
- The first and last points of a graph of daily or longer AQI aggregates now
  agree with `pm2_5`'s for the same reason.
- A database that keeps no daily summary for `pm2_5` no longer raises an
  error when a day, week, month or year of `pm2_5_aqi` is asked for; the
  archive records answer.

## 7.3 11/01/2026
- The sample report ships in Danish, Italian, Norwegian (Bokmål) and
  Swedish, as well as German, French, Dutch and Spanish: set `lang = da`,
  `it`, `no` or `sv` on the report.  The Italian and Norwegian plot-period
  tabs are WeeWX's own Seasons translations.  Corrections welcome -- file an
  issue at https://github.com/chaunceygardiner/weewx-purple/issues.
- The sample report's hourly strip covers the last 24 elapsed hours, one
  cell per real hour, across a clock change.  It was built from 24
  wall-clock hours, bucketed on the wall clock.  For a day after each
  change, that gave a 25-hour strip with one two-hour cell in November and
  23 cells in March.  In the repeated hour, the newest hour was missing.
  The "Hours above Good" tile, which counts the cells, was off by the same
  amount.  On fall-back day two adjacent cells now carry the same label
  (the clock read that time twice).  For a day after spring-forward, the
  strip's first and last labels match, a day apart.
- On WeeWX 4.x, an hour with no data in the strip now shows as a gray cell
  in its place, as it already did on WeeWX 5.  Before, the gap closed up and
  the later cells shifted left.
- A week, month or year minimum of `pm2_5_aqi` or `pm2_5_aqi_color` came
  back empty when any day in the period had no PM2.5 readings at all (a
  catch-up day nothing could fill).  It is now the minimum over the days that
  have readings.
- When weewxd rebuilds its engine without restarting (it does after some
  errors), the AQI xtype is no longer registered a second time; each rebuild
  used to stack another copy ahead of the first.  The xtype also accepts the
  options WeeWX passes every xtype, so WeeWX no longer has to catch an error
  and call again without them, and it refuses a type it does not serve
  before doing anything else.
- A reading carrying NaN, Infinity, or a number too large for a float in
  any numeric field, or a PM concentration above 1,000,000 µg/m³, is
  rejected as not sane.  Python's JSON parser accepts all of them, and each
  would raise in the EPA correction or the AQI calculation.  Real readings
  top out in the low thousands, even in wildfire smoke.
- A reading with a negative PM concentration, or a relative humidity
  outside 0 to 100, is rejected as not sane.  A garbage humidity drove the
  corrected pm2_5 to 0, which was stored as a real clean-air reading, and a
  negative pm1_0 or pm10_0 was stored as it came.  Each of these checks
  covers the second sensor's fields too, whichever of them a reading
  carries, and so does the check that the two sensors agree, which now
  also covers the atm fields pm1_0 and pm10_0 are averaged from.
- A reading carrying only some of the second sensor's fields no longer
  stops WeeWX from starting: each is taken only if it is there.
- Internal: weewxd's shutdown is recognized by the running weewxd's own
  Terminate class rather than by the name Terminate, so another library's
  class of that name can never be mistaken for it.
- The sample report's `<html lang>` carries only the language.  A `lang`
  written as a locale spec reached the page with its encoding or modifier
  (`de.UTF-8`, `de@euro`), and before WeeWX 5.1 with its country too
  (`de_DE.UTF-8`).  None is a valid language tag, so the page failed HTML
  validation.

## 7.2.2 09/30/2026
- A sensor is read by IP address rather than by name, as purple-proxy has
  done since 4.1.  A PurpleAir that has lost its WAN connection drops into
  setup mode, and in that mode it answers a request addressed by name with a
  redirect to its own `PurpleAir-xxxx.lan` name, which nothing on the LAN
  can resolve, so a station reading a sensor directly lost every reading for
  as long as the WAN was down.  weewx-purple now resolves a sensor's
  `hostname` itself on every read and fetches that address, which the sensor
  answers normally in setup mode.  Proxies are still read by name.
- The manual's troubleshooting page explains read timeouts every two
  minutes or so: the sensor is also sending its readings to a third-party
  server, such as Weather Underground, that is failing, and it does not
  answer on the LAN while each send waits.  The fix is in the sensor's
  registration; purple-proxy's manual says how to confirm it.
- When fresh concentrations arrive after an outage, the log line saying so
  now says how long they were missing ("Fresh concentrations available again
  after 13 min."), so an outage can be read whole from that one line,
  even when the "Found no fresh concentrations to insert." line that
  began it is in an earlier log.

## 7.2.1 09/15/2026
- The sample report renders again on Python 3.11 and earlier, which
  includes Debian bookworm.  Since 7.2 the page was not generated there, and
  the log read "cannot find 'aqi_tops'" (issue #18).  The page itself is
  unchanged.

## 7.2 09/02/2026
- The sample report is now a page rather than a headline.  It opens with a
  six-segment dial of the US EPA AQI categories, the category the current
  reading falls in, that category's health sentence, and all three
  particulate sizes -- pm1_0, pm2_5 and pm10_0 -- side by side; until now
  the page showed one of the three and spent the AQI color on a line of
  text.  Below it are the day's peak, average and low AQI (the peak with
  the time it happened), a count of the hours above Good, and a strip of
  the last 24 hours with one cell per hour colored by its category, so a
  smoke day is legible at a glance.  The four period plots stay where they
  were, in their own card behind the same Day/Week/Month/Year tabs.
- The page wears your station's name.  Its heading and browser title are
  now built from [Station] location in weewx.conf -- "Palo Alto, CA Air
  Quality" rather than "WeeWX-Purple Demo Page" -- because the report that
  ships with an extension is the one most stations actually put on their
  site, and it should not announce the extension to their visitors.  A
  station that has set no location gets a plain "Air Quality".  The
  location sits inside the translatable phrase rather than being glued to
  it, so each language places it and its preposition where it belongs.
- Twenty new translatable strings come with it -- the six category names,
  their six health sentences, the card headings and the tile labels -- and
  German, French, Dutch and Spanish translations of every one.  The
  sample report's own dictionary, lang/en.conf, also gains labels for pm1_0 and
  pm10_0, which the page now shows.
- The plots are a little taller (image_height 180 -> 230) and are drawn in
  the page's purple rather than the stock blue.  Particulate readouts now
  carry one decimal: a clean day reads 0.9, 3.0, 1.6 rather than 1, 3, 2.
- The options weewx-purple has its own default for -- poll_secs, and each
  source's port and timeout -- are now written into weewx.conf COMMENTED
  OUT rather than live.  Existing installations are untouched: an upgrade
  never rewrites an existing weewx.conf, so whatever your [Purple] section
  says today it goes on saying.  On a fresh install the option is visible
  with the value it is set to, but it is the extension that supplies that
  value, so a station that leaves it commented follows the default forward
  if a later release improves it; uncommenting it pins the station to the
  value written there.  What stays live is each source's enable and
  hostname -- the switch and the placeholder you have to replace with your
  own -- and the [StdReport] entries the report engine needs.  Each
  hostname's comment now leads with PLACEHOLDER, so the one kind of line
  that breaks the extension if you leave it alone says so first rather than
  last.

## 7.1 08/28/2026
- ACTION REQUIRED for installations running WeeWX earlier than 4.6:
  weewx-purple now requires WeeWX 4.6 or later and will refuse to
  install or start on anything older.  The demo report's template uses
  $gettext and $lang, which arrived in WeeWX 4.6.0 (02/04/2022); on an
  earlier WeeWX the page did not fall back to English, it rendered the
  placeholders literally ($gettext("Day") in place of the tab labels,
  and a lang="$lang" attribute).  The version check compares the parts
  as integers, so the 4.10 series -- which sorts below "4.6" as text --
  is correctly accepted.
- A report set back to lang = en under a non-English [StdReport]
  [[Defaults]] lang now gets the US month/day year-plot axis back.  Each
  lang file overrides the year plot's x_label_format, but lang/en.conf
  set nothing, and a lang file is merged per report -- so an English
  report under [[Defaults]] lang = de rendered an English page with a
  German day-month axis.  en.conf now restates the default, and a test
  requires every lang file to set it.
- The skin no longer shadows its own translations.  skin.conf carried
  its own copy of the two observation labels and of the year plot's
  x_label_format, and WeeWX merges skin.conf back over the lang file, so
  those copies overrode the language -- but only for a report whose lang
  was set in skin.conf itself, where a German page kept English plot
  titles and a US month/day date axis.  Setting the language the
  documented way, in weewx.conf, was never affected.  Both values now
  live only in `lang/<lang>.conf`, and a test fails if either comes back.
  The lang files' [Units] [[Labels]] entries are gone too -- purple.py
  registers those two unit labels in WeeWX's process-global dictionary,
  which is consulted first, so a lang file could never have translated
  them and the entries were a trap for translators.  Set the language in
  weewx.conf ([StdReport] [[PurpleReport]] lang = de, or [[Defaults]]):
  weewx.conf is merged after skin.conf, and a stock WeeWX 5 weewx.conf
  carries [[Defaults]] lang = en, which overrides a lang set in skin.conf.
- An archive record whose interval is NULL no longer stops WeeWX.  The
  archive backfill added in 7.0 reads the record's own interval to work
  out the period it covers; a record that carries no value at all for it
  raised an error on WeeWX's main thread, which brings weewxd down with a
  traceback pointing at this extension.  Such a record now falls back to
  the configured archive interval, as one that omits the field entirely
  always has.
- The archive backfill now asks a proxy for the whole of the period it is
  filling, on an archive interval that is not a whole number of minutes.
  WeeWX reports the interval of such a record in fractional minutes -- 90
  seconds as 1.5 -- and the fraction was being dropped, so the backfill
  asked for the last 60 seconds of a 90 second period.  Affects software
  record generation only; with hardware record generation the interval
  comes from the console.

## 7.0 08/26/2026
- ACTION REQUIRED for existing installations that poll a purple-proxy:
  change timeout to 1 in every [[ProxyN]] section of weewx.conf.  A proxy
  answers out of its own database on the local network, so a second is
  ample; if it has not answered by then, it is down.  This matters more
  than it used to: the same timeout now governs the archive backfill
  below, which runs on WeeWX's main thread once per archive record, and a
  long catchup would otherwise wait out the timeout for every record.
  New installs are written with timeout = 1, and a [[ProxyN]] section that
  specifies no timeout at all now defaults to 1 rather than 10; an upgrade
  never alters an existing weewx.conf.
- The startup log now reports the archive interval this extension is
  working from, alongside poll_secs and fresh_secs.  It is the interval
  WeeWX itself archives on -- the console's under hardware record
  generation, weewx.conf's under software -- and it sets the window used
  for a record that arrives without one.
- Archive records for periods WeeWX was not running for -- the records a
  logger hands over at startup catchup -- now have pm1_0, pm2_5 and
  pm10_0 filled in from a purple-proxy's archive history, so an outage no
  longer leaves a gap in the pm columns.  The pm2_5 written is the same
  US EPA corrected value the live path stores.  Only periods this
  extension contributed no readings to are touched; a period WeeWX did
  see keeps the average it computed.  For a period that has just closed
  and that no proxy has archived yet, the proxy's current reading -- an
  average of the last two minutes -- stands in, but only while the period
  is still inside those two minutes.
  For any period further back that no proxy can answer for, the pm fields
  are left empty rather than filled with a value that says nothing about
  that period.  This requires a proxy: with only directly-polled sensors
  configured there is no history to ask for, and nothing changes.

## 6.0.1 08/24/2026
- A sensor whose BME280 has failed (or was never fitted) reports no
  temperature, humidity, dewpoint or pressure at all, and its readings
  are rejected.  The log now says so plainly, and names the chips the
  sensor did report finding (hardwarediscovered).  Previously this
  surfaced as a bare missing-key message, which sent users looking for
  a bug in this extension rather than at the sensor.
- The configuration stanza install.py writes into weewx.conf on a fresh
  install now carries explanatory comments -- what poll_secs does, that
  a Proxy is an instance of purple-proxy and a Sensor a piece of
  hardware, which values to replace.  Contributed by Tom Keffer.  An
  existing weewx.conf is untouched by an upgrade, as always.

## 6.0 07/31/2026
- The demo page is now translatable, entirely through WeeWX's own
  mechanisms.  Every string the page renders is either a gettext-style
  [Texts] key (the English string IS the key, and a report falls back
  to English one string at a time, so a partial translation is fine),
  an observation label ([Labels] [[Generic]]) or a unit label
  ([Units] [[Labels]]), all merged from `lang/<lang>.conf` over
  skin.conf.  The skin ships lang/en.conf, the reference dictionary:
  a test now fails if a rendered string is missing from it, or if it
  carries a string nothing renders.  Set the language per report with
  `lang = <code>` in weewx.conf ([StdReport] [[PurpleReport]]).
  Language support needs WeeWX 4.6 or later.
- German, French, Dutch and Spanish ship with the skin: lang/de.conf,
  fr.conf, nl.conf and es.conf are complete translations of the
  dictionary (a test keeps each complete, so new strings cannot ship
  untranslated; another pins the plot-period tabs to the translations
  of WeeWX's own Seasons skin).  Corrections are welcome -- file an
  issue -- as are further languages; a lang file is a self-contained,
  no-code contribution.
- The plots are now drawn with the skin's own OpenSans fonts (the same
  fonts WeeWX's Seasons skin ships): the built-in bitmap font cannot
  draw the accented characters of the translated plot labels.
- The pm2_5 label (the concentration plots' title) is now the standard
  short form PM2.5 -- PM2,5 in the translations, per European agency
  usage -- replacing "Concentration of Particles < 2.5 Micrometers".
- A user manual now ships in docs/, published at
  https://chaunceygardiner.github.io/weewx-purple/ (installation,
  configuration, fields in reports, translating, troubleshooting).
- Insane readings are now logged as warnings (were logged as info).

## 5.0.1 07/19/2026
Action required: none for typical installs.  Only if you added a
pm2_5_aqi/pm2_5_aqi_color column to your database schema, see below.

- $current.pm2_5_aqi and $current.pm2_5_aqi_color showed wrong,
  non-integer values in reports generated in real time by weewxd: WeeWX's
  accumulator folded the loop-injected AQI fields into the archive record
  with its default avg extractor (an averaged AQI is meaningless -- AQI is
  a non-linear transform of concentration; an averaged RGB color can
  belong to no EPA category at all), and $current used that record value
  instead of the AQI xtype.  (Found via a bug report against the sibling
  weewx-airlink extension, which shares this code; the bug has existed
  since AQI was first inserted into loop packets.)  The extension now
  registers extractor = noop for both fields (the same pattern WeeWX's
  own defaults use for windSpeed), so archive-record lookups fall through
  to the xtype and real-time, standalone, and graphed values all agree.
  An [Accumulator] entry in weewx.conf still takes precedence, so a
  deliberate override keeps working.
- If you added an AQI column to your database schema (not suggested by
  this extension's README, but possible), the accumulator no longer fills
  it.  Add to weewx.conf:
  ```
  [StdWXCalculate]
      [[Calculations]]
          pm2_5_aqi = prefer_hardware
          pm2_5_aqi_color = prefer_hardware
  ```
  This computes the stored values through the AQI xtype -- correctly
  EPA-rounded, unlike the averaged values stored before this release.

## 5.0 07/18/2026
Action required: none for typical installs.  If a report used
$span.pm2_5_aqi.sum, remove it (see below).

- The 'first' and 'last' aggregates of pm2_5_aqi/pm2_5_aqi_color produced
  invalid SQL and always failed.  Fixed.
- The 'count' aggregate of pm2_5_aqi returned the AQI *of the record count*
  rather than the count.  It now returns the count.
- The 'sum' aggregate of pm2_5_aqi is no longer accepted: the AQI of summed
  concentrations is not a meaningful quantity.  (Its SQL was invalid anyway,
  so it never actually worked.)
- Aggregates over a timespan whose length is a multiple of 24 hours (e.g.,
  a trailing 24-hour window) wrongly took the daily-summary fast path even
  when the span did not start at local midnight, silently including data
  from outside the span.  The fast path now requires both endpoints on
  local midnight.
- The Hazardous-category AQI slope was wrong: the code anchored AQI 500 at
  425.4 ug/m^3, but the EPA definition anchors it at 325.4 (May 2024 AirNow
  Technical Assistance Document, breakpoint-table footnote 4).  Hazardous
  AQIs were understated by up to ~100 points: 250 ug/m^3 is AQI 350 (was
  reported as 325); 325.4 ug/m^3 is AQI 500 (was reported as 400).
  As in prior releases, AQI values above 500 continue on the same slope
  (per the TAD); with the corrected anchor they begin at 325.4 ug/m^3
  rather than 425.4.  AQI values of 300 and below (PM2.5 up to 225.4
  ug/m^3) are computed exactly as before; readings only differ during
  Hazardous-category air.
  Because AQI is computed on demand from stored pm2_5, history in the
  Hazardous range (e.g., wildfire smoke events) will re-render with the
  corrected, higher values.
- A sensor temperature of exactly 0 degrees F caused pm2_5 to be dropped
  from loop packets.  Fixed.
- The EPA correction now applies the low-concentration formula at exactly
  343 ug/m^3, matching the EPA definition (previously high-concentration).
- Sensor sanity checks now accept whole-number readings (JSON integers)
  where floats are expected, reject JSON booleans where integers are
  expected, and reject a non-string DateTime with a clear reason.
- 'Found no fresh concentrations to insert' is now logged once per outage
  instead of on every loop packet; recovery is logged.
- Removed dead code: the unused purple-proxy helpers get_proxy_version and
  get_earliest_timestamp, and the unused utc_now.
- Tests moved to tests/ at the top level and expanded from 4 to 97 (96%
  coverage; uncovered: only the poller loop and import-time version
  guards); all aggregation SQL now executes against a real database in
  the tests.
- README rewritten.  Fixed a broken config example ([[Sensor]] instead of
  [[Sensor1]]) that made a copy-pasted config silently inoperable, and
  removed the bogus starup_timeout option (never read by the code).

## 4.1 07/12/2026
- weewx could fail to shut down if SIGTERM arrived while Purple was
  fetching the first sensor reading at startup: the fetch's broad
  exception handlers swallowed weewxd's Terminate.  Shutdown is now
  passed through.

## 4.0.3 01/14/2025
Fix SQL for MySQL.

## 4.0.2 01/14/2025
Fix color for hazardous.  Fix tests.

## 4.0.1 12/15/2024
Update index colors to use EPA color forumulas
(See table 2 (pg. 4 at  https://document.airnow.gov/technical-assistance-document-for-the-reporting-of-daily-air-quailty.pdf )

## 4.0 11/12/2024
Update to EPA 2024 AQI Calculation.
See: https://www.epa.gov/system/files/documents/2024-02/pm-naaqs-air-quality-index-fact-sheet.pdf

## 3.9.2 04/30/2024
Added WeeWX 5 install instructions. (Issue #6)
Fix for mysql complaining about select statement. (Issue #7)

## 3.9.1 03/27/2024
When checking for freshness, consider a reading old if its age is > MAx(120s, 3*poll_secs).

## 3.9 03/02/2024
Speed up aggregations of xtype AQI by inserting the type at the front.

## 3.8 02/01/2024
better logging when sensors wildly differ

## 3.7 01/18/2024
Clean up code, was checking for stale readings in two places.

## 3.6 01/10/2024
Include hostname in log entry when ignoring insane readings due to age or insanity.

## 3.5 12/03/2023
Tweak check for old readings so readings don't age out before the next poll.

## 3.4 10/26/2023
Enhance sanity check to look for wild discrepancies between a and b sensors.

## 3.3 04/23/2023
Add missing instruction in README to install python3-dateutil.
Make poll interval (poll_secs) configurable (default: 15s).

## 3.2 10/07/2022
When computing AQI, round to nearest integer (rather than truncate).

## 3.1 08/27/2021
Switch to 2021 US EPA Correction (see https://www.epa.gov/sites/default/files/2021-05/documents/toolsresourceswebinar_purpleairsmoke_210519b.pdf)

## 3.0.2 03/23/2021
Fix broken labels for aqi and aqi_color observation types.

## 3.0.1 12/02/2020
Minor changes when dealing with unavailble values.
Minor code cleanup.

## 3.0 10/31/2020
1. Switch to using the new US EPA correction for PM2.5.  See:
   (https://cfpub.epa.gov/si/si_public_file_download.cfm?p_download_id=539905&Lab=CEMM)
   This correction is always applied.  The LRAPA and UNBC corrections have
   been removed.

   If the user wants access to raw PM2.5; or to the LRAPA and UNBC corrections,
   do NOT upgrade to 3.0.

## 2.1.1 08/30/2020
1. Tweak to AQI calculations.  Per EPA spec at
   https://www3.epa.gov/airnow/aqi-technical-assistance-document-sept2018.pdf
   PM2.5 concentrations need to be truncated to 1 decimal place
   before the AQI is calculated.

## 2.1 08/29/2020
1. Add support for LRAPA conversions (useful for wild fires).
   pm2_5_lrapa
   pm2_5_lrapa_aqi
   pm2_5_lrapa_aqi_color

## 2.0 07/31/2020
1. Release of weewx-purple.
2. Purple no longer creates a separate purple.sdb database.
3. 2.0 Requires the wview_extended schema in WeeWX 4.

## 2.0.b2 07/31/2020
1. Fix for $current.pm2_5_aqi_color
2. Add demo skin at `<HTML_ROOT>/purple`

## 2.0.b1 07/31/2020
1. 2.x drops the separate purple database in favor of WeeWX 4's
   new schema that includes air quality fields.  WeeWX 4's
   xtypes feature is used to compute AQI from pm2_5.  This
   works for all cases, including graphing by imagegenerator.

## 1.0 01/18/2020
Initial release of weewx-purple.
