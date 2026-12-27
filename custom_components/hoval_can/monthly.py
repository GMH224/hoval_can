"""Monthly key figures for the Hoval CAN integration (v0.5.6).

One value per calendar month for: brine inlet, brine outlet, brine difference,
COP heating, COP hot water, COP total without and with the electric heater.

Two layers, like health.py:

  MonthlyModel    Pure Python: no Home Assistant, no clock, no I/O. Fed one
                  Sample per minute; accumulates the open month, closes it when
                  a sample of a later month arrives, keeps the closed months.
  MonthlyTracker  HA glue: 60 s timer, Store, long-term statistics, signal.

Storage of the result: one row per month in Home Assistant's long-term
statistics (external statistics ``hoval_can:monthly_*``), dated in the LAST HOUR
OF THE MONTH IT DESCRIBES, so January's value belongs to January in every chart.
The row is written when the month is closed, i.e. at the first sample after
midnight, or whenever HA is back. Every closed month is offered again at
startup; the recorder overwrites a row with the same start time, so this never
duplicates and repairs a write that was lost.

A figure without enough data is None: the sensor is Unknown and no row is
written, never a doubtful number.

COP figures are total heat / total electricity of the month (not the mean of COP
readings). Both sides come from the calibrated model (const.model_heat_kw,
coordinator.heat_pump_total_kw): they describe operating conditions, NOT wear.
Only the brine figures are measured.
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN, MONTHLY_HISTORY_MAX, MONTHLY_LOW_MODULATION, MONTHLY_MAX_GAP_S,
    MONTHLY_MIN_BRINE_S, MONTHLY_MIN_COVERAGE_S, MONTHLY_MIN_ELEC_KWH,
    MONTHLY_PUBLISH_INTERVAL_S, MONTHLY_SAMPLE_INTERVAL_S,
    MONTHLY_SAVE_DELAY_S, MONTHLY_STORE_SUFFIX, STORAGE_VERSION, monthly_signal,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Figure:
    """One monthly figure. key = sensor/statistic id suffix."""
    key: str
    name: str
    unit: str
    icon: str
    decimals: int
    unit_class: str | None = None


FIGURES: tuple[Figure, ...] = (
    Figure("brine_in", "Monthly Brine In", "°C", "mdi:thermometer-chevron-up", 1, "temperature"),
    Figure("brine_out", "Monthly Brine Out", "°C", "mdi:thermometer-chevron-down", 1, "temperature"),
    Figure("brine_difference", "Monthly Brine Difference", "K", "mdi:thermometer-lines", 1),
    Figure("cop_heating", "Monthly COP Heating", "COP", "mdi:radiator", 2),
    Figure("cop_hot_water", "Monthly COP Hot Water", "COP", "mdi:water-boiler", 2),
    Figure("cop_total", "Monthly COP Total Without Electric Heater", "COP", "mdi:heat-pump", 2),
    Figure("cop_total_with_heater", "Monthly COP Total With Electric Heater", "COP", "mdi:heat-pump-outline", 2),
)


@dataclass
class Sample:
    """Plant state for one interval. kW values; None = unknown."""
    month: str                          # local "YYYY-MM"
    known: bool                         # connected and compressor on/off known
    hp_elec_kw: float = 0.0             # heat pump incl. pumps, compressor on
    hp_heat_kw: float | None = 0.0      # None = generator temperature unknown
    hot_water: bool = False             # heat pump works on the tank
    heater_kw: float = 0.0              # electric heater (heat = electricity)
    aux_kw: float = 0.0                 # standby, heating pump in pauses
    modulation: float | None = None
    brine_in_c: float | None = None     # settled readings only
    brine_out_c: float | None = None


@dataclass
class Totals:
    """Sums of the open month (seconds, K·s, kWh)."""
    month: str = ""
    covered_s: float = 0.0
    in_s: float = 0.0
    in_sum: float = 0.0
    out_s: float = 0.0
    out_sum: float = 0.0
    diff_s: float = 0.0
    diff_sum: float = 0.0
    sh_heat: float = 0.0
    sh_elec: float = 0.0
    hw_heat: float = 0.0
    hw_elec: float = 0.0
    heater: float = 0.0
    aux: float = 0.0

    def add(self, s: Sample, dt: float) -> None:
        if not s.known:
            return
        self.covered_s += dt
        h = dt / 3600.0
        # Heat unknown: leave out both sides, a one-sided sum would bias the COP.
        if s.hp_elec_kw > 0.0 and s.hp_heat_kw is not None:
            if s.hot_water:
                self.hw_heat += s.hp_heat_kw * h
                self.hw_elec += s.hp_elec_kw * h
            else:
                self.sh_heat += s.hp_heat_kw * h
                self.sh_elec += s.hp_elec_kw * h
        self.heater += s.heater_kw * h
        self.aux += s.aux_kw * h
        if s.brine_in_c is not None:
            self.in_s += dt
            self.in_sum += s.brine_in_c * dt
        if s.brine_out_c is not None:
            self.out_s += dt
            self.out_sum += s.brine_out_c * dt
        # Difference only at low compressor speed: it grows with the load, so
        # months with different loads would not be comparable otherwise.
        if (s.brine_in_c is not None and s.brine_out_c is not None
                and s.modulation is not None
                and s.modulation <= MONTHLY_LOW_MODULATION):
            self.diff_s += dt
            self.diff_sum += (s.brine_in_c - s.brine_out_c) * dt

    def values(self, final: bool) -> dict[str, float | None]:
        """All figures. final=True applies the minimum-data rules."""
        if final and self.covered_s < MONTHLY_MIN_COVERAGE_S:
            return {f.key: None for f in FIGURES}
        min_s = MONTHLY_MIN_BRINE_S if final else 60.0
        min_kwh = MONTHLY_MIN_ELEC_KWH if final else 0.1

        def mean(total: float, seconds: float) -> float | None:
            return total / seconds if seconds >= min_s else None

        def cop(heat: float, elec: float, basis: float | None = None) -> float | None:
            return heat / elec if (elec if basis is None else basis) >= min_kwh else None

        hp_heat, hp_elec = self.sh_heat + self.hw_heat, self.sh_elec + self.hw_elec
        raw = {
            "brine_in": mean(self.in_sum, self.in_s),
            "brine_out": mean(self.out_sum, self.out_s),
            "brine_difference": mean(self.diff_sum, self.diff_s),
            "cop_heating": cop(self.sh_heat, self.sh_elec),
            "cop_hot_water": cop(self.hw_heat, self.hw_elec),
            "cop_total": cop(hp_heat, hp_elec),
            "cop_total_with_heater": cop(
                hp_heat + self.heater, hp_elec + self.heater + self.aux,
                hp_elec + self.heater),
        }
        return {k: None if v is None else round(v, 2) for k, v in raw.items()}


@dataclass
class MonthlyModel:
    """Open month plus closed months [{"month": "2027-01", "values": {...}}]."""
    open: Totals = field(default_factory=Totals)
    closed: list[dict[str, Any]] = field(default_factory=list)

    def add_sample(self, s: Sample, dt: float) -> dict[str, Any] | None:
        """Add one interval. Returns the record of a month closed by it."""
        record = None
        if not self.open.month:
            self.open.month = s.month
        elif s.month > self.open.month:
            record = {"month": self.open.month,
                      "values": self.open.values(final=True),
                      "days_covered": round(self.open.covered_s / 86400.0, 1)}
            self.closed = (self.closed + [record])[-MONTHLY_HISTORY_MAX:]
            self.open = Totals(month=s.month)
        elif s.month < self.open.month:
            return None                 # clock moved back: do not mix months
        if dt > 0.0:
            self.open.add(s, min(dt, MONTHLY_MAX_GAP_S))
        return record

    @property
    def last(self) -> dict[str, Any] | None:
        return self.closed[-1] if self.closed else None

    def to_dict(self) -> dict[str, Any]:
        return {"open": asdict(self.open), "closed": list(self.closed)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MonthlyModel":
        model = cls()
        raw = d.get("open")
        if isinstance(raw, dict) and isinstance(raw.get("month"), str):
            for f in fields(Totals):
                v = raw.get(f.name)
                if f.name == "month":
                    model.open.month = v
                elif isinstance(v, (int, float)):
                    setattr(model.open, f.name, float(v))
        for rec in d.get("closed") or []:
            if (isinstance(rec, dict) and isinstance(rec.get("month"), str)
                    and isinstance(rec.get("values"), dict)):
                model.closed.append(rec)
        return model


def last_hour_of(month: str, tz) -> datetime:
    """Start of the last hour of a local month ("2027-01" → 31 Jan 23:00)."""
    year, mon = (int(x) for x in month.split("-"))
    nxt = datetime(year + mon // 12, mon % 12 + 1, 1)
    return (nxt - timedelta(hours=1)).replace(tzinfo=tz)


def statistic_id(hass: HomeAssistant, entry, key: str) -> str:
    """hoval_can:monthly_<key>; further heat pumps get their entry id added."""
    entries = hass.config_entries.async_entries(DOMAIN)
    first = not entries or entries[0].entry_id == entry.entry_id
    suffix = "" if first else f"_{entry.entry_id.lower()}"
    return f"{DOMAIN}:monthly_{key}{suffix}"


def write_statistics(hass: HomeAssistant, entry, figures: tuple[Figure, ...],
                     records: list[dict[str, Any]]) -> bool:
    """Queue one row per month and figure (also used by the calibration,
    v0.5.7). False = recorder not available, the caller tries again."""
    if "recorder" not in hass.config.components:
        return False
    try:
        from homeassistant.components.recorder.models import StatisticMeanType
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )
        tz = dt_util.get_default_time_zone()
        for fig in figures:
            rows = [
                {"start": last_hour_of(r["month"], tz), "mean": v, "min": v, "max": v}
                for r in records
                if (v := r["values"].get(fig.key)) is not None
            ]
            if rows:
                async_add_external_statistics(hass, {
                    "source": DOMAIN,
                    "statistic_id": statistic_id(hass, entry, fig.key),
                    "name": f"Hoval {fig.name}",
                    "unit_of_measurement": fig.unit,
                    "unit_class": fig.unit_class,
                    "has_sum": False,
                    "mean_type": StatisticMeanType.ARITHMETIC,
                }, rows)
    except Exception as err:  # noqa: BLE001 — never break sampling
        _LOGGER.warning("Hoval CAN: could not write monthly statistics (%s)", err)
    return True


class MonthlyTracker:
    """HA glue: samples the coordinator once a minute."""

    def __init__(self, hass: HomeAssistant, entry, coordinator) -> None:
        self.hass = hass
        self._entry = entry
        self._coord = coordinator
        self.model = MonthlyModel()
        self.last_calibration: date | None = None   # set by the user (date.py)
        self._store: Store = Store(
            hass, STORAGE_VERSION,
            f"{DOMAIN}_{entry.entry_id}_{MONTHLY_STORE_SUFFIX}",
        )
        self._unsub = None
        self._last_mono: float | None = None
        self._save_due = 0.0
        self._publish_due = 0.0
        self._imported = False

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def async_start(self) -> None:
        try:
            stored = await self._store.async_load()
            if isinstance(stored, dict):
                self.model = MonthlyModel.from_dict(stored)
                raw = stored.get("last_calibration")
                if isinstance(raw, str):
                    self.last_calibration = date.fromisoformat(raw)
        except Exception as err:  # noqa: BLE001 — never block startup
            _LOGGER.warning(
                "Hoval CAN monthly: could not load stored data (%s) — "
                "starting fresh", err)
        self._unsub = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=MONTHLY_SAMPLE_INTERVAL_S))

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        try:
            await self._store.async_save(self._to_store())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Hoval CAN monthly: final save failed (%s)", err)

    def _to_store(self) -> dict[str, Any]:
        cal = self.last_calibration
        return {**self.model.to_dict(),
                "last_calibration": cal.isoformat() if cal else None}

    async def async_set_last_calibration(self, value: date) -> None:
        self.last_calibration = value
        await self._store.async_save(self._to_store())

    # ── sampling ──────────────────────────────────────────────────────────
    def _sample(self, month: str) -> Sample:
        c = self._coord
        active = c.heat_pump_active if c.connected else None
        if active is None:
            return Sample(month=month, known=False)
        aux = c.standby_kw
        if not active and not c.pumps_active and c.heating_pump_active:
            aux += c.heating_pump_kw    # pause; passive cooling is left out
        s = Sample(month=month, known=True, aux_kw=aux,
                   heater_kw=c.heater_power_kw if c.electric_heater_on else 0.0)
        if active:
            s.hp_elec_kw = c.heat_pump_total_kw or 0.0
            s.hp_heat_kw = c.heat_output_kw
            s.hot_water = c.compressor_on_dhw
            s.modulation = c.model_modulation
            if c.brine_settled:
                s.brine_in_c = c.read_brine_in_c()
                s.brine_out_c = c.read_brine_out_c()
        return s

    @callback
    def _tick(self, now: datetime) -> None:
        mono = time.monotonic()
        dt = 0.0 if self._last_mono is None else mono - self._last_mono
        self._last_mono = mono
        if not self._imported:
            self._imported = self._write_statistics(self.model.closed)
        local = dt_util.as_local(now)
        closed = self.model.add_sample(self._sample(local.strftime("%Y-%m")), dt)
        if closed is not None:
            _LOGGER.info("Hoval CAN: month %s closed: %s",
                         closed["month"], closed["values"])
            if self._imported and not self._write_statistics([closed]):
                self._imported = False      # retry with the next sample
        # One pending delayed save at any time: Store also writes it when HA
        # shuts down, so a restart loses nothing but the downtime itself.
        if closed is not None or mono >= self._save_due:
            self._store.async_delay_save(self._to_store, MONTHLY_SAVE_DELAY_S)
            self._save_due = mono + MONTHLY_SAVE_DELAY_S
        # The state changes once a month; attributes are refreshed rarely so the
        # recorder is not filled with month-to-date values.
        if closed is not None or mono >= self._publish_due:
            self._publish_due = mono + MONTHLY_PUBLISH_INTERVAL_S
            async_dispatcher_send(self.hass, monthly_signal(self._entry.entry_id))

    # ── long-term statistics ──────────────────────────────────────────────
    def statistic_id(self, key: str) -> str:
        return statistic_id(self.hass, self._entry, key)

    def _write_statistics(self, records: list[dict[str, Any]]) -> bool:
        return write_statistics(self.hass, self._entry, FIGURES, records)

    def snapshot(self) -> dict[str, Any]:
        """Block for downloadable diagnostics."""
        return {"open_month": asdict(self.model.open),
                "closed_months": self.model.closed[-14:],
                "statistics_written": self._imported,
                "last_calibration": str(self.last_calibration or "")}
