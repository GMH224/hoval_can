"""Brine monitor (v0.5.8): message when the brine leaving the heat pump gets cold.

A MESSAGE, NOT A PROTECTION: the integration only listens and cannot stop the
heat pump. The limits in const.py are provisional.

  BrineModel     pure state machine, no Home Assistant, no clock
  BrineMonitor   reads the outlet sensor every 30 s, stores, notifies

  watch   running and below 5 °C for 5 minutes
  check   running and below 4 °C for 3 minutes; replaces watch
  normal  again after 10 minutes above 6 °C
  None    no valid reading → shown as unknown, never as normal

A steady temperature is not a failure: the time of the last report counts, not
that of the last change (coordinator.read_brine_out_c).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    BRINE_CHECK_C, BRINE_CHECK_S, BRINE_CLEAR_C, BRINE_CLEAR_S,
    BRINE_EPISODES_MAX, BRINE_MONITOR_GAP_S, BRINE_MONITOR_INTERVAL_S,
    BRINE_MONITOR_STORE, BRINE_WATCH_C, BRINE_WATCH_S, DOMAIN,
    PERSIST_SAVE_DELAY_S, STORAGE_VERSION, brine_monitor_signal,
)

_LOGGER = logging.getLogger(__name__)
NORMAL, WATCH, CHECK = "normal", "watch", "check"


class BrineModel:
    """Feed step() in time order. Returns the level that was newly reached."""

    def __init__(self) -> None:
        self.level = NORMAL
        self.valid = False
        self.value: float | None = None
        self.lowest: float | None = None            # ever, while running
        self.lowest_at: str | None = None
        self.episodes: list[dict[str, Any]] = []    # newest last
        self._last: float | None = None
        self._since: dict[str, float | None] = dict.fromkeys((WATCH, CHECK, NORMAL))

    @property
    def status(self) -> str | None:
        return self.level if self.valid else None

    def step(self, ts: float, when: str, value: float | None, running: bool) -> str | None:
        gap = self._last is None or not 0 <= ts - self._last <= BRINE_MONITOR_GAP_S
        self._last, self.value, self.valid = ts, value, value is not None
        if value is None or gap:
            self._since = dict.fromkeys(self._since)
        if value is None:
            return None
        if running and (self.lowest is None or value < self.lowest):
            self.lowest, self.lowest_at = value, when
        held = {
            WATCH: self._held(WATCH, running and value < BRINE_WATCH_C, ts),
            CHECK: self._held(CHECK, running and value < BRINE_CHECK_C, ts),
            NORMAL: self._held(NORMAL, value > BRINE_CLEAR_C, ts),
        }
        new = None
        if held[CHECK] >= BRINE_CHECK_S and self.level != CHECK:
            new = CHECK
        elif held[WATCH] >= BRINE_WATCH_S and self.level == NORMAL:
            new = WATCH
        elif self.level != NORMAL and held[NORMAL] >= BRINE_CLEAR_S:
            self.level = NORMAL
            self.episodes[-1]["end"] = when
        if new is not None:
            if self.level == NORMAL:
                self.episodes.append({"start": when, "level": new, "lowest": value, "end": None})
                del self.episodes[:-BRINE_EPISODES_MAX]
            self.level = new
            self.episodes[-1]["level"] = new
        if self.level != NORMAL and running:
            ep = self.episodes[-1]
            ep["lowest"] = min(ep["lowest"], value)
        return new

    def _held(self, key: str, true: bool, ts: float) -> float:
        """Seconds the condition has been true without interruption."""
        if not true:
            self._since[key] = None
            return -1.0
        if self._since[key] is None:
            self._since[key] = ts
        return ts - self._since[key]

    def to_dict(self) -> dict[str, Any]:
        return {"level": self.level, "lowest": self.lowest,
                "lowest_at": self.lowest_at, "episodes": self.episodes}

    @classmethod
    def from_dict(cls, d: Any) -> BrineModel:
        m = cls()
        if not isinstance(d, dict):
            return m
        m.episodes = [e for e in d.get("episodes") or []
                      if isinstance(e, dict) and isinstance(e.get("lowest"), (int, float))]
        # An open episode goes on after a restart, without a second message.
        if d.get("level") in (WATCH, CHECK) and m.episodes and m.episodes[-1].get("end") is None:
            m.level = d["level"]
        if isinstance(d.get("lowest"), (int, float)):
            m.lowest, m.lowest_at = float(d["lowest"]), d.get("lowest_at")
        return m


class BrineMonitor:
    """One per config entry, created only with a brine outlet sensor."""

    def __init__(self, hass: HomeAssistant, entry, coordinator) -> None:
        self.hass = hass
        self._entry = entry
        self._coord = coordinator
        self.model = BrineModel()
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_{BRINE_MONITOR_STORE}")
        self._unsub = None

    async def async_start(self) -> None:
        try:
            self.model = BrineModel.from_dict(await self._store.async_load())
        except Exception as err:  # noqa: BLE001 — never block startup
            _LOGGER.warning("Hoval CAN brine monitor: stored data not readable (%s)", err)
        self._unsub = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=BRINE_MONITOR_INTERVAL_S))

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        try:
            await self._store.async_save(self.model.to_dict())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Hoval CAN brine monitor: could not save (%s)", err)

    @callback
    def _tick(self, now: datetime) -> None:
        before = (self.model.status, self.model.value, self.model.lowest)
        # Without a connection it is not known whether the compressor runs.
        running = self._coord.connected and self._coord.heat_pump_active is True
        value = self._coord.read_brine_out_c()
        when = dt_util.as_local(now).isoformat(timespec="minutes")
        new = self.model.step(now.timestamp(), when, value, running)
        if new is not None:
            self._notify(new, value)
        if before != (self.model.status, self.model.value, self.model.lowest):
            self._store.async_delay_save(self.model.to_dict, PERSIST_SAVE_DELAY_S)
            async_dispatcher_send(self.hass, brine_monitor_signal(self._entry.entry_id))

    def _notify(self, level: str, value: float) -> None:
        limit = BRINE_CHECK_C if level == CHECK else BRINE_WATCH_C
        text = (f"The brine leaves the heat pump at {value:.1f} °C, below {limit:g} °C. "
                "Possible causes: high load for a long time, clogged filter, weak brine "
                "pump, air in the circuit. "
                + ("Please check the filter and the pressure and call the installer. "
                   if level == CHECK else "Please keep an eye on it. ")
                + "Hoval CAN only reports, it cannot stop the heat pump.")
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass, text, f"Hoval CAN: brine cold ({level})",
                f"{DOMAIN}_{self._entry.entry_id}_brine")     # check replaces watch
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("%s (%s)", text, err)

    def snapshot(self) -> dict[str, Any]:
        return {"status": self.model.status or "unknown", "value": self.model.value,
                "limits": {"watch": BRINE_WATCH_C, "check": BRINE_CHECK_C,
                           "clear": BRINE_CLEAR_C}, **self.model.to_dict()}
