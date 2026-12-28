"""Home Assistant side of the calibration (v0.5.7): sampling, files, results.

  every minute   one Minute into memory and into the minute log; the house load
                 is the average over the minute (about a third less uncertainty
                 than one reading per minute in the replay of December 2026)
  23:00          find the jumps since the last night, keep one line per jump,
                 refresh the estimate
  first 23:00 of a month
                 close the previous month: deviations, wear status, long-term
                 statistics and, only if switched on, the automatic correction

Only runs when a house load sensor is selected. Nothing is ever sent to the
heat pump. All arithmetic (calibration.py) and all file access run in the
executor, not in the event loop.

Files: <config>/hoval_can_log/<entry id>/
  minutes_YYYY-MM-DD.csv(.gz)   one line per minute, UTC days, 13 months
  jumps.csv                     one line per usable jump, kept for ever
  jumps_until_YYYY-MM-DD.csv    jumps of an earlier formula or setting (v0.5.8)

Basis (v0.5.8): formula version, source temperature, pump power and sensors in
use. When it changes, all jumps and months still covered by the minute log are
recalculated in the background; older months are kept but no longer used for wear.
They contain the load profile of the house: never publish them, never put them
under www.
"""
from __future__ import annotations

import asyncio
import gzip
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event, async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import calibration as cal
from .const import (
    CAL_BUFFER_MIN, CAL_HOUSE_MAX_KW, CAL_HOUSE_STALE_S, CAL_LOG_DIR,
    CAL_LOG_FLUSH_S, CAL_LOG_KEEP_DAYS, CAL_LOG_KEEP_DAYS_OFF, CAL_NIGHT_HOUR,
    CAL_STORE_SUFFIX, CONF_AUTO_CORRECTION, CONF_MINUTE_LOG, DOMAIN,
    DP_DHW_ACTUAL, DP_FLOW_TEMP, DP_HEAT_GEN, DP_OUTDOOR_TEMP, DP_RETURN_TEMP,
    DP_STATUS_HC, DP_STATUS_WW, DP_THERMAL_POWER, DP_WEZ_CYCLES,
    DP_WEZ_ELEC_TOTAL, MODEL_FORMULA, MONTHLY_HISTORY_MAX, RAW_HEAT_TOTAL,
    RAW_HOURS, RAW_PUMP_SPEED, STORAGE_VERSION, WEAR_EVENTS_MAX,
    calibration_signal,
)
from .monthly import Figure, statistic_id, write_statistics

_LOGGER = logging.getLogger(__name__)

FIGURES: tuple[Figure, ...] = (
    Figure("deviation_heating", "Monthly Deviation Heating", "%", "mdi:radiator", 1),
    Figure("deviation_high_speed", "Monthly Deviation High Speed", "%", "mdi:speedometer", 1),
    Figure("deviation_hot_water", "Monthly Deviation Hot Water", "%", "mdi:water-boiler", 1),
)
_HEADER = ",".join(cal.MINUTE_FIELDS)
_JUMP_HEADER = ",".join(cal.JUMP_FIELDS)


# ── Files (executor only) ─────────────────────────────────────────────────
class MinuteFiles:
    """Append-only daily CSV files; finished days are compressed."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self._checked: set[str] = set()     # files whose header is known to fit

    def _path(self, day: date) -> str:
        return os.path.join(self.folder, f"minutes_{day.isoformat()}.csv")

    def _append(self, path: str, header: str, lines: list[str]) -> None:
        text = "".join(x + "\n" for x in lines)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size == 0:
            text = header + "\n" + text
        else:
            with open(path, "rb") as fh:            # cut off by a power failure?
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    text = "\n" + text
            if path not in self._checked:
                # After an update the columns may differ: start a new block with
                # its own header, the reader handles several per file.
                with open(path, encoding="utf-8", errors="replace") as fh:
                    last = [x.strip() for x in fh if x.startswith("t,")][-1:]
                if last != [header]:
                    text = "\n" * text.startswith("\n") + header + "\n" + text.lstrip("\n")
        self._checked.add(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)

    def append_minutes(self, minutes: list[cal.Minute]) -> None:
        os.makedirs(self.folder, exist_ok=True)
        days: dict[date, list[str]] = {}
        for m in minutes:
            day = datetime.fromtimestamp(m.t * 60, timezone.utc).date()
            days.setdefault(day, []).append(cal.minute_to_row(m))
        for day, lines in days.items():
            self._append(self._path(day), _HEADER, lines)

    def append_jumps(self, jumps: list[cal.Jump]) -> None:
        if jumps:
            os.makedirs(self.folder, exist_ok=True)
            self._append(os.path.join(self.folder, "jumps.csv"), _JUMP_HEADER,
                         [",".join("" if v is None else str(v) for v in cal.jump_to_list(j))
                          for j in jumps])

    def days(self) -> list[date]:
        """Days with a minute file, oldest first."""
        out = set()
        for name in os.listdir(self.folder) if os.path.isdir(self.folder) else ():
            if name.startswith("minutes_") and name.endswith((".csv", ".csv.gz")):
                try:
                    out.add(date.fromisoformat(name[8:18]))
                except ValueError:
                    pass
        return sorted(out)

    def replace_jumps(self, jumps: list[cal.Jump], today: date) -> None:
        """New jump file after a recalculation; the old one is kept."""
        path = os.path.join(self.folder, "jumps.csv")
        if os.path.exists(path):
            old, n = os.path.join(self.folder, f"jumps_until_{today.isoformat()}"), 1
            name = old + ".csv"
            while os.path.exists(name):
                n += 1
                name = f"{old}_{n}.csv"
            os.replace(path, name)
        self._checked.discard(path)
        self.append_jumps(jumps)

    def tidy(self, today: date, keep_days: int) -> None:
        """Compress finished days, delete days older than keep_days."""
        if not os.path.isdir(self.folder):
            return
        for name in sorted(os.listdir(self.folder)):
            if not name.startswith("minutes_") or not name.endswith((".csv", ".csv.gz")):
                continue
            path = os.path.join(self.folder, name)
            try:
                day = date.fromisoformat(name[8:18])
            except ValueError:
                continue
            if (today - day).days > keep_days:
                os.remove(path)
            elif name.endswith(".csv") and day < today - timedelta(days=1):
                with open(path, "rb") as src:
                    data = src.read()
                if os.path.exists(path + ".gz"):    # late lines of that day
                    with gzip.open(path + ".gz", "rb") as old:
                        data = old.read() + data
                with gzip.open(path + ".gz.tmp", "wb") as dst:
                    dst.write(data)
                os.replace(path + ".gz.tmp", path + ".gz")
                os.remove(path)

    def load(self, since: int, today: date) -> list[cal.Minute]:
        """Minutes from `since` on, to continue after a restart."""
        found: dict[int, cal.Minute] = {}
        day = datetime.fromtimestamp(since * 60, timezone.utc).date()
        while day <= today:
            for path, opener in ((self._path(day) + ".gz", gzip.open), (self._path(day), open)):
                if not os.path.exists(path):
                    continue
                try:
                    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
                        header: list[str] = []
                        for line in fh:
                            if line.startswith("t,"):
                                header = line.strip().split(",")
                                continue
                            m = cal.minute_from_row(header, line) if header else None
                            if m is not None and m.t >= since:
                                found[m.t] = m
                except (OSError, EOFError) as err:
                    _LOGGER.warning("Hoval CAN calibration: %s not readable (%s)", path, err)
            day += timedelta(days=1)
        return [found[t] for t in sorted(found)]


class MinuteMean:
    """Time-weighted average of a power sensor since the last call."""

    def __init__(self) -> None:
        self._value: float | None = None
        self._since = 0.0
        self._sum = self._time = 0.0

    def update(self, value: float | None, now: float) -> None:
        """The sensor shows `value` from `now` on; None = not usable."""
        if self._value is not None and now > self._since:
            self._sum += self._value * (now - self._since)
            self._time += now - self._since
        self._value, self._since = value, now

    def take(self, value: float | None, now: float) -> float | None:
        """Close the interval. `value` is the present reading: None there means
        the sensor has failed, so nothing is returned. At least half of the
        minute must have been usable."""
        self.update(value, now)
        total, seconds = self._sum, self._time
        self._sum = self._time = 0.0
        if value is None:
            return None
        return total / seconds if seconds >= 30.0 else value


def _month_start(month: str, tz) -> int:
    """First minute (UTC epoch minutes) of a local month."""
    local = datetime(int(month[:4]), int(month[5:7]), 1, tzinfo=tz)
    return int(local.timestamp() // 60)


def _next_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


class CalibrationTracker:
    """One per config entry, created only with a house load sensor."""

    def __init__(self, hass: HomeAssistant, entry, coordinator) -> None:
        self.hass = hass
        self._entry = entry
        self._coord = coordinator
        self.auto = bool(entry.options.get(CONF_AUTO_CORRECTION, False))
        self.log_on = bool(entry.options.get(CONF_MINUTE_LOG, True))
        self._files = MinuteFiles(hass.config.path(CAL_LOG_DIR, entry.entry_id))
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_{CAL_STORE_SUFFIX}")
        # persistent results
        self.jumps: list[cal.Jump] = []
        self.done = 0                       # last minute examined for jumps
        self.month = ""                     # open month
        self.covered: dict[str, int] = {}   # month → minutes with meter and model
        self.months: list[dict[str, Any]] = []
        self.correction = cal.no_correction()
        self.reasons: dict[str, str] = {}
        self.left_out: dict[str, int] = {}  # this month
        self.wear: dict[str, Any] = cal.wear_status([])
        self.events: list[dict[str, Any]] = []  # sudden changes, never removed (v0.5.8)
        self.basis = ""                     # basis of the stored results (v0.5.8)
        self.recalculated: str | None = None
        self.now_basis = cal.basis_key(
            coordinator.source_temp_c, coordinator.heating_pump_kw,
            coordinator.brine_entity_id is not None,
            coordinator.solar_entity_id is not None)
        # derived / runtime
        self.estimate = cal.Estimate()
        self.brine: dict[str, float | None] = {}
        self.last_run: str | None = None
        self.minutes: list[cal.Minute] = []
        self._unsaved: list[cal.Minute] = []
        self._house = MinuteMean()
        self._flush_due = 0.0
        self._unsubs: list[Any] = []
        self._imported = False
        self._lock = asyncio.Lock()
        self._file_lock = asyncio.Lock()
        self._file_error = False

    # ── used by the coordinator ───────────────────────────────────────────
    @property
    def correcting(self) -> bool:
        return self.auto

    def factor(self, hot_water: bool, modulation: float | None) -> float:
        return cal.correction_factor(self.correction, hot_water, modulation)

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def async_start(self) -> None:
        try:
            stored = await self._store.async_load()
            if isinstance(stored, dict):
                self._from_store(stored)
        except Exception as err:  # noqa: BLE001 — never block startup
            _LOGGER.warning("Hoval CAN calibration: could not load stored data "
                            "(%s) — starting fresh", err)
        if not self.auto:
            # Off means off: switching it on again starts from zero, in steps.
            self.correction, self.reasons = cal.no_correction(), {}
        now = dt_util.utcnow()
        t = int(now.timestamp() // 60)
        since = max(t - CAL_BUFFER_MIN, self.done - 60)
        try:
            self.minutes = await self.hass.async_add_executor_job(
                self._files.load, since, now.date())
            self._to_basis(self.minutes)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Hoval CAN calibration: could not read the minute log (%s)", err)
        self._refresh(await self.hass.async_add_executor_job(
            self._evaluate, list(self.jumps), t))
        self._unsubs = [
            async_track_time_change(self.hass, self._tick, second=59),
            async_track_time_change(self.hass, self._async_night,
                                    hour=CAL_NIGHT_HOUR, minute=1, second=5),
            async_track_state_change_event(
                self.hass, [self._coord.house_entity_id], self._house_changed),
            # Home Assistant does not unload entries when it shuts down.
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_shutdown),
        ]
        if self.basis != self.now_basis:
            self._entry.async_create_background_task(
                self.hass, self._async_recalculate(), "hoval_can recalculation")

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        await self._async_save_all()

    async def _async_shutdown(self, _event) -> None:
        self._unsubs.pop()                  # this listener has just been used
        await self.async_stop()

    async def _async_save_all(self) -> None:
        async with self._lock:              # let a running nightly job finish
            await self._async_flush()
            try:
                await self._store.async_save(self._to_store())
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Hoval CAN calibration: final save failed (%s)", err)

    def _to_store(self) -> dict[str, Any]:
        return {
            "jumps": [cal.jump_to_list(j) for j in self.jumps],
            "done": self.done, "month": self.month, "covered": self.covered,
            "months": self.months, "correction": self.correction,
            "reasons": self.reasons, "left_out": self.left_out, "wear": self.wear,
            "last_run": self.last_run, "events": self.events,
            "basis": self.basis, "recalculated": self.recalculated,
        }

    def _from_store(self, d: dict[str, Any]) -> None:
        self.jumps = [j for raw in d.get("jumps") or [] if (j := cal.jump_from_list(raw))]
        self.done = int(d.get("done") or 0)
        self.month = str(d.get("month") or "")
        self.covered = {str(k): int(v) for k, v in (d.get("covered") or {}).items()}
        self.months = [m for m in d.get("months") or []
                       if isinstance(m, dict) and isinstance(m.get("month"), str)
                       and isinstance(m.get("values"), dict)]
        for k in cal.KINDS:
            v = (d.get("correction") or {}).get(k)
            if isinstance(v, (int, float)) and abs(v) <= cal.CAL_LIMIT[k]:
                self.correction[k] = float(v)
        self.reasons = dict(d.get("reasons") or {})
        self.left_out = dict(d.get("left_out") or {})
        self.last_run = d.get("last_run")
        self.events = [e for e in d.get("events") or [] if isinstance(e, dict)]
        self.basis = str(d.get("basis") or "")
        self.recalculated = d.get("recalculated")
        self.wear = cal.wear_status(self.months, self.now_basis)

    # ── recalculation after a change of formula or settings (v0.5.8) ──────
    def _to_basis(self, minutes: list[cal.Minute], held: float | None = None):
        c = self._coord
        return cal.to_basis(minutes, c.source_temp_c, c.heating_pump_kw,
                            c.brine_entity_id is not None, held)

    async def _async_recalculate(self) -> None:
        async with self._lock:
            try:
                await self._async_recalculate_job()
            except Exception:  # noqa: BLE001 — tried again in the night
                _LOGGER.exception("Hoval CAN calibration: recalculation failed")

    async def _async_recalculate_job(self) -> None:
        """Caller holds the lock."""
        if self.basis == self.now_basis:
            return
        await self._async_flush()
        now = dt_util.utcnow()
        t = int(now.timestamp() // 60)
        tz = dt_util.get_default_time_zone()
        this_month = _month_start(dt_util.as_local(now).strftime("%Y-%m"), tz)
        before = (self.basis, len(self.jumps))
        jumps, left_out, done, first = await self.hass.async_add_executor_job(
            self._rebuild, this_month)
        self.jumps, self.left_out = cal.prune(jumps, t), left_out
        self.done = max(self.done, done)
        changed = []
        for i, rec in enumerate(self.months):
            start, end = (_month_start(rec["month"], tz),
                          _month_start(_next_month(rec["month"]), tz))
            # Only if the log holds everything this month was made of.
            if first is not None and first < end and (first <= start or i == 0):
                self.months[i] = await self.hass.async_add_executor_job(
                    cal.month_record, rec["month"], jumps, start, end,
                    float(rec.get("days_covered") or 0.0))
                self.months[i]["basis"] = self.now_basis
                changed.append(self.months[i])
        # A correction belongs to the reference it was found with.
        self.correction, self.reasons = cal.no_correction(), {}
        self.wear = cal.wear_status(self.months, self.now_basis)
        self.basis = self.now_basis
        self.recalculated = now.isoformat(timespec="minutes")
        if changed and self._imported:
            self._imported = write_statistics(self.hass, self._entry, FIGURES, changed)
        self._refresh(await self.hass.async_add_executor_job(
            self._evaluate, list(self.jumps), t))
        await self._store.async_save(self._to_store())
        try:
            await self.hass.async_add_executor_job(
                self._files.replace_jumps, jumps, now.date())
        except OSError as err:
            _LOGGER.warning("Hoval CAN calibration: files not writable (%s)", err)
        _LOGGER.info("Hoval CAN calibration: recalculated for '%s' (was '%s'): "
                     "%d jumps (were %d), %d of %d months", self.now_basis,
                     before[0] or "v0.5.7", len(jumps), before[1], len(changed),
                     len(self.months))
        async_dispatcher_send(self.hass, calibration_signal(self._entry.entry_id))

    def _rebuild(self, this_month: int):
        """All jumps of the minute log, day by day (executor, little memory)."""
        solar = self._coord.solar_entity_id is not None
        jumps: list[cal.Jump] = []
        left_out: dict[str, int] = {}
        done, first, held, tail = 0, None, None, []
        for day in self._files.days():
            start = int(datetime(day.year, day.month, day.day,
                                 tzinfo=timezone.utc).timestamp() // 60)
            new = [m for m in self._files.load(start, day) if m.t < start + 1440]
            if not new:
                continue
            first = new[0].t if first is None else first
            held = self._to_basis(new, held)
            block = [m for m in tail if m.t > start - 120] + new
            found, lost, done = cal.find_jumps(block, done, solar)
            jumps += found
            if start >= this_month:
                for k, n in lost.items():
                    left_out[k] = left_out.get(k, 0) + n
            tail = new
        return jumps, left_out, done, first

    # ── every minute ──────────────────────────────────────────────────────
    def _read_house(self) -> float | None:
        kw = self._coord.read_power_kw(self._coord.house_entity_id, CAL_HOUSE_STALE_S)
        # Below zero is impossible for a house: meter and inverter briefly out
        # of step in changing sunshine.
        return kw if kw is not None and 0.0 <= kw <= CAL_HOUSE_MAX_KW else None

    @callback
    def _house_changed(self, _event) -> None:
        self._house.update(self._read_house(), time.monotonic())

    def _sample(self, t: int) -> cal.Minute:
        c = self._coord
        m = cal.Minute(t=t, house=self._house.take(self._read_house(), time.monotonic()))
        # No age limit: at night the panel sensor correctly stays at 0.
        solar = c.read_power_kw(c.solar_entity_id)
        m.solar = None if solar is None else max(0.0, solar)
        outdoor = c.get_value(DP_OUTDOOR_TEMP)
        m.outdoor = None if outdoor is None else float(outdoor)
        active = c.heat_pump_active if c.connected else None
        if active is None:
            return m
        m.on, m.ref, m.used = int(active), c.heat_pump_reference_kw, c.heat_pump_total_kw
        m.heater = c.heater_power_kw if c.electric_heater_on else 0.0
        m.cooling = int(bool(c.passive_cooling_on))
        gen = c.get_value(DP_HEAT_GEN)
        m.t_gen = None if gen is None else float(gen)
        if active:
            m.water, m.speed = int(c.compressor_on_dhw), c.model_modulation
            m.live = int(c.onoff_source == "heat_pump_power")
            if c.brine_settled:
                m.brine_in, m.brine_out = c.read_brine_in_c(), c.read_brine_out_c()
        elif c.heating_pump_active and not c.pumps_active:
            m.pump = c.heating_pump_kw
        m.brine_used, m.source, m.formula = c.brine_used_c, c.source_temp_c, MODEL_FORMULA
        self._add_health_values(m)
        return m

    def _add_health_values(self, m: cal.Minute) -> None:
        """Values the calibration does not use (v0.5.8): Home Assistant deletes
        them after about 10 days, a better health index needs a whole winter."""
        c = self._coord

        def num(dp_id: int, scale: float = 1.0, whole: bool = False):
            v = c.get_value(dp_id)
            if not isinstance(v, (int, float)):
                return None
            return round(v * scale) if whole else float(v)

        m.flow, m.ret = num(DP_FLOW_TEMP), num(DP_RETURN_TEMP)
        m.tank, m.heat = num(DP_DHW_ACTUAL), num(DP_THERMAL_POWER)
        age = c.age_s(DP_THERMAL_POWER)
        m.heat_age = None if age is None else int(age // 60)
        m.elec_total = num(DP_WEZ_ELEC_TOTAL, 1000.0, True)
        m.starts = num(DP_WEZ_CYCLES, 1.0, True)
        m.hc, m.hw = num(DP_STATUS_HC, 1.0, True), num(DP_STATUS_WW, 1.0, True)
        m.heat_total = c.raw_value(RAW_HEAT_TOTAL)
        m.hours = c.raw_value(RAW_HOURS)
        m.pump_speed = c.raw_value(RAW_PUMP_SPEED)

    @callback
    def _tick(self, now: datetime) -> None:
        t = int(now.timestamp() // 60)
        if self.minutes and t <= self.minutes[-1].t:
            return                          # clock moved back, or fired twice
        m = self._sample(t)
        self.minutes.append(m)
        self._unsaved.append(m)
        if len(self.minutes) > CAL_BUFFER_MIN + 60:
            del self.minutes[:60]
        month = dt_util.as_local(now).strftime("%Y-%m")
        self.month = self.month or month
        if m.house is not None and m.on is not None:
            self.covered[month] = self.covered.get(month, 0) + 1
        if not self._imported:
            self._imported = write_statistics(self.hass, self._entry, FIGURES, self.months)
        mono = time.monotonic()
        if mono >= self._flush_due:
            self._flush_due = mono + CAL_LOG_FLUSH_S
            self._entry.async_create_background_task(
                self.hass, self._async_flush(), "hoval_can minute log")

    async def _async_flush(self) -> None:
        async with self._file_lock:
            batch, self._unsaved = self._unsaved, []
            if not batch:
                return
            try:
                await self.hass.async_add_executor_job(self._files.append_minutes, batch)
                self._file_error = False
            except asyncio.CancelledError:
                # Shutdown while writing: hand the lines to the final flush.
                # A line written twice does no harm, minutes are unique.
                self._unsaved = batch + self._unsaved
                raise
            except OSError as err:
                self._unsaved = (batch + self._unsaved)[-CAL_BUFFER_MIN:]
                if not self._file_error:
                    _LOGGER.warning("Hoval CAN calibration: minute log not "
                                    "writable (%s), trying again", err)
                self._file_error = True

    # ── every night ───────────────────────────────────────────────────────
    def _evaluate(self, jumps: list[cal.Jump], t: int):
        return cal.estimate(jumps, t), cal.brine_slope(jumps)

    @callback
    def _refresh(self, result) -> None:
        self.estimate, self.brine = result

    async def _async_night(self, now: datetime) -> None:
        async with self._lock:
            try:
                await self._async_recalculate_job()     # if it failed at the start
                await self._async_night_job(now)
            except Exception:  # noqa: BLE001 — sampling must go on
                _LOGGER.exception("Hoval CAN calibration: nightly evaluation failed")

    async def _async_night_job(self, now: datetime) -> None:
        run = self.hass.async_add_executor_job
        await self._async_flush()
        t = int(now.timestamp() // 60)
        solar = self._coord.solar_entity_id is not None
        found, left_out, done = await run(
            cal.find_jumps, list(self.minutes), self.done, solar)
        month = dt_util.as_local(now).strftime("%Y-%m")
        self.month = self.month or month
        closed: list[dict[str, Any]] = []
        jumps = cal.prune(self.jumps + found, t)
        tz = dt_util.get_default_time_zone()
        while self.month < month:           # also after months without HA
            start, end = _month_start(self.month, tz), _month_start(_next_month(self.month), tz)
            days = self.covered.pop(self.month, 0) / 1440.0
            if days > 0 or any(start <= j.t < end for j in jumps):
                closed.append(await run(cal.month_record, self.month, jumps, start, end, days))
                closed[-1]["basis"] = self.now_basis
            self.month = _next_month(self.month)
            self.left_out = {}
        self.jumps, self.done = jumps, done
        for k, n in left_out.items():
            self.left_out[k] = self.left_out.get(k, 0) + n
        if closed:
            self.months = (self.months + closed)[-MONTHLY_HISTORY_MAX:]
            before = self.wear
            self.wear = await run(cal.wear_status, list(self.months), self.now_basis)
            if self.wear["sudden"] is not None:
                # Kept for good: the status itself may calm down once the new
                # level is part of the history.
                self.events = (self.events + [{
                    "month": closed[-1]["month"], "change_pct": self.wear["sudden"],
                    "basis": self.now_basis, "found": now.isoformat(timespec="minutes"),
                }])[-WEAR_EVENTS_MAX:]
            self._notify_wear(before)
            if self.auto:
                await self._async_correct(jumps, _month_start(month, tz) - 1)
            if self._imported and not write_statistics(
                    self.hass, self._entry, FIGURES, closed):
                self._imported = False
            _LOGGER.info("Hoval CAN calibration: %s closed: %s, wear %s",
                         closed[-1]["month"], closed[-1]["values"], self.wear["status"])
        self._refresh(await run(self._evaluate, list(jumps), t))
        self.last_run = now.isoformat(timespec="minutes")
        await self._store.async_save(self._to_store())
        try:
            await run(self._files.append_jumps, found)
            await run(self._files.tidy, now.astimezone(timezone.utc).date(),
                      CAL_LOG_KEEP_DAYS if self.log_on else CAL_LOG_KEEP_DAYS_OFF)
        except OSError as err:
            _LOGGER.warning("Hoval CAN calibration: files not writable (%s)", err)
        async_dispatcher_send(self.hass, calibration_signal(self._entry.entry_id))

    async def _async_correct(self, jumps: list[cal.Jump], until: int) -> None:
        def work():
            return cal.next_correction(jumps, until, dict(self.correction),
                                       cal.estimate(jumps, until))
        new, why = await self.hass.async_add_executor_job(work)
        hit = [k for k in cal.KINDS
               if why.get(k) == "limit_reached" and self.reasons.get(k) != "limit_reached"]
        self.correction, self.reasons = new, why
        if hit:
            self._notify("limit", "Hoval CAN: correction limit reached",
                         "The automatic correction has reached its limit for: "
                         + ", ".join(k.replace("_", " ") for k in hit)
                         + ". It will not go further. Please check the house "
                         "meter, new large consumers and the heat pump.")

    # ── notices ───────────────────────────────────────────────────────────
    def _notify_wear(self, before: dict[str, Any]) -> None:
        w = self.wear
        if w["sudden"] is not None and before.get("sudden") is None:
            self._notify("sudden", "Hoval CAN: sudden change in power use",
                         f"Last month the heat pump used {w['sudden']:+.1f} % "
                         "compared with the expectation from the earlier months. "
                         "Check for a new large consumer or a changed meter "
                         "first, then the heat pump.")
        elif w["status"] in ("watch", "check") and before.get("status") != w["status"]:
            self._notify("wear", "Hoval CAN: rising power use",
                         f"The heat pump uses about {w['drift_total']} % more "
                         "electricity than at the start of the record, with the "
                         "brine temperature taken into account.")

    def _notify(self, key: str, title: str, text: str) -> None:
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass, text, title, f"{DOMAIN}_{self._entry.entry_id}_{key}")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("%s: %s (%s)", title, text, err)

    # ── for sensors and diagnostics ───────────────────────────────────────
    def statistic_id(self, key: str) -> str:
        return statistic_id(self.hass, self._entry, key)

    @property
    def last(self) -> dict[str, Any] | None:
        return self.months[-1] if self.months else None

    def jumps_this_month(self) -> dict[str, int]:
        month = dt_util.as_local(dt_util.utcnow()).strftime("%Y-%m")
        start = _month_start(month, dt_util.get_default_time_zone())
        own = [j for j in self.jumps if j.t >= start]
        return {"total": len(own),
                cal.HEATING: sum(not j.is_water for j in own),
                cal.HIGH_SPEED: sum(j.is_high_speed for j in own),
                cal.HOT_WATER: sum(j.is_water for j in own)}

    def snapshot(self) -> dict[str, Any]:
        """Block for downloadable diagnostics. No house load values."""
        return {
            "mode": "correcting" if self.auto else "watching",
            "minute_log": self.log_on,
            "minutes_in_memory": len(self.minutes),
            "last_run": self.last_run,
            "jumps_kept": len(self.jumps),
            "jumps_this_month": self.jumps_this_month(),
            "left_out_this_month": self.left_out,
            "estimate": {k: {"value": self.estimate.value[k], "error": self.estimate.error[k],
                             "jumps": self.estimate.jumps[k]} for k in cal.KINDS},
            "brine_effect": self.brine,
            "correction": self.correction,
            "correction_reasons": self.reasons,
            "wear": self.wear,
            "sudden_changes": self.events,
            "basis": self.basis,
            "recalculated": self.recalculated,
            "jumps_with_neighbour": sum(j.near for j in self.jumps),
            "months": self.months[-14:],
            "statistics_written": self._imported,
        }
