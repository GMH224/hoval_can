"""Hoval CAN coordinator: manages TCP connection and frame decoding."""
from __future__ import annotations

import asyncio
import logging
import random
import socket
import struct
import time
from collections import deque
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    CMD_READ_RESP_BE, CMD_READ_RESP_LE,
    CONF_HEATER_POWER, DEFAULT_HEATER_POWER_KW, DEFAULT_PORT,
    CONF_COOLING_POWER, DEFAULT_COOLING_POWER_W,
    CONF_SOURCE_TEMP, DEFAULT_SOURCE_TEMP_C,
    CONF_BRINE_ENTITY, CONF_BRINE_OUT_ENTITY, CONF_HOUSE_ENTITY, CONF_SOLAR_ENTITY,
    BRINE_SETTLE_S, BRINE_STALE_S, BRINE_HOLD_S, RAW_GROUPS, RAW_MAX_KEYS,
    BRINE_MIN_VALID_C, BRINE_MAX_VALID_C,
    CONF_BRINE_PUMP_POWER, DEFAULT_BRINE_PUMP_POWER_W,
    CONF_HEATING_PUMP_POWER, DEFAULT_HEATING_PUMP_POWER_W,
    CONF_STANDBY_POWER, DEFAULT_STANDBY_POWER_W,
    DOMAIN, FRAME_END, FRAME_SEP, FRAME_TIMEOUT, STALE_TIMEOUT,
    DATA_STALE_TIMEOUT, MAX_RX_BUFFER, RX_RESYNC_KEEP,
    RATE_SAMPLE_INTERVAL, THROUGHPUT_WINDOW_S, ERROR_RATE_WINDOW_S,
    RATE_MIN_ELAPSED_S,
    HEATER_DETECTION_MARGIN, NULL_SENTINELS,
    RECONNECT_DELAY, RECONNECT_DELAY_MAX, RECONNECT_BACKOFF,
    SCHEDULE_GROUPS, SENSOR_BY_DPID, STRUCT_FMT, TBYTES,
    TCP_KEEPALIVE_IDLE, TCP_KEEPALIVE_INTERVAL, TCP_KEEPALIVE_COUNT,
    DP_DHW_ACTUAL, DP_DHW_SETPOINT, DP_STATUS_WW,
    DP_STATUS_HC, HC_STATUS_PASSIVE_COOLING, HC_STATUS_HEATING, DP_STATUS_HP,
    DP_HEAT_GEN, DP_MODULATION, DHW_STATUS_CHARGING,
    COMPRESSOR_RUNNING_MODULATION,
    DP_OPMSG, MODEL_INPUT_DPIDS, SH_VALIDATED_MAX_MODULATION,
    DHW_MODULATION_CURVE, MODEL_MIN_MODULATION, DHW_REGIME_MIN_TGEN,
    OPMSG_OVERRIDE_GUARD_S, OPMSG_FRESH_S, MODULATION_FRESH_S, OPMSG_STALE_WARN_S,
    DP_HP_POWER, HP_POWER_FRESH_S,
    HEATER_BOOST_MIN_SETPOINT, HEATER_LATCH_FALLBACK_DHW,
    interp_curve, model_elec_kw, model_heat_kw, brine_correction_k,
    PERSISTENT_DPIDS, PERSIST_SAVE_DELAY_S, STORAGE_VERSION,
    connection_signal, cooling_signal, dp_signal, heater_signal,
)

_LOGGER = logging.getLogger(__name__)

# Typed config entry (ICS `runtime-data` rule). Declared here so the
# platform modules can import it without importing the package __init__.
type HovalConfigEntry = ConfigEntry["HovalCANCoordinator"]

# v0.3.2 optimisation (behaviour-neutral): value-field byte length for BE
# frames precomputed once per process. STR and unmapped datapoints are absent
# → .get() returns None, matching the previous per-frame branch chain exactly.
_BE_VLEN: dict[int, int] = {
    dp_id: TBYTES[desc.typename]
    for dp_id, desc in SENSOR_BY_DPID.items()
    if desc.typename != "STR" and desc.typename in TBYTES
}


def _windowed_rate(samples, current_value: int, now: float,
                   window_s: float, min_elapsed_s: float):
    """Sliding-window rate, in units per second, or None if not yet meaningful.

    ``samples`` is an oldest→newest iterable of (monotonic_t, value). The
    reference is the oldest snapshot still inside the window, so the rate spans
    up to ``window_s``. ``current_value`` (the live counter) and ``now`` form
    the leading edge — this keeps the rate correct when the stream goes idle
    (counter flat ⇒ rate decays to 0) without needing a fresh snapshot."""
    ref = None
    for t, v in samples:
        if now - t <= window_s:      # oldest snapshot within the window
            ref = (t, v)
            break
    if ref is None:
        return None
    elapsed = now - ref[0]
    if elapsed < min_elapsed_s:
        return None
    return (current_value - ref[1]) / elapsed


class HovalCANCoordinator:
    """Manages the TCP connection to the Hoval WLAN gateway.

    Parses incoming CAN-BUS frames and dispatches HA dispatcher signals.
    Strictly read-only — nothing is ever written to the bus.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass        = hass
        self._entry      = entry
        self._entry_id: str = entry.entry_id
        self._host: str  = entry.data["host"]
        self._port: int  = entry.data.get("port", DEFAULT_PORT)
        self._data: dict[int, Any] = {}
        # v0.5.8: (group, number, DpId) → [last, min, max, received, changes]
        self._raw: dict[tuple[int, int, int], list[int]] = {}
        # ── Hot-path caches (v0.3.2 optimisation — behaviour-neutral) ──────
        # dp_signal() builds an f-string; _update_dp runs for every decoded
        # frame (~every 2 s, plus replay bursts), so the per-dpid signal
        # string is memoised. The derived-state signal strings are computed
        # once. Proven equivalent by the unchanged v0.3.1 test suite.
        self._dp_signal_cache: dict[int, str] = {}
        self._heater_signal: str = heater_signal(self._entry_id)
        self._cooling_signal: str = cooling_signal(self._entry_id)
        self._connection_signal: str = connection_signal(self._entry_id)
        self._connected  = False
        self._task: asyncio.Task | None = None
        self._stop       = False
        self._heater_on: bool | None = None
        self._cooling_on: bool | None = None
        # v0.5.0: True once the compressor has run during the current DHW
        # charge (status 8). The heater only ever follows a compressor phase.
        self._dhw_compressor_ran: bool = False
        # v0.5.1: True once the compressor has run AND stopped during the
        # current DHW charge — the hand-over to the heater on a boost charge.
        # After it, a running compressor is heating the house, not the tank.
        self._dhw_handover_done: bool = False
        # v0.5.2: stuck-operating-message guard (monotonic seconds).
        # _opmsg_off_at: when a LIVE 20053 frame last switched to 0 (or was the
        #   first live 0 on this connection). Restored values never set it.
        # _mod_running_at: when the latest modulation frame > threshold
        #   arrived; cleared by a modulation frame at/below the threshold.
        # Both are cleared on disconnect (_reset_compressor_evidence).
        self._opmsg_off_at: float | None = None
        self._mod_running_at: float | None = None
        # v0.5.3: when each datapoint was last RECEIVED on this connection
        # (every frame, changed or not; injectable clock _now). Restored values
        # have no entry. Cleared on disconnect.
        self._rx_at: dict[int, float] = {}
        self._connected_at: float | None = None
        self._opmsg_stale_warned: bool = False
        # v0.5.3: space-heating modulation prior for the minutes of a run
        # before its first modulation poll (polled only every ~15 min).
        self._sh_mod_prior: float | None = None
        self._run_started_at: float | None = None
        self._run_mod_seen: bool = False
        self._was_active: bool | None = None
        # v0.5.5: optional measured brine temperature (settled values only).
        self._brine_active_since: float | None = None
        self._brine_settled_c: float | None = None
        self._brine_settled_at: float | None = None
        # v0.5.0: frames dropped because their (group, number) did not match
        # the sensor's expected source — surfaced in diagnostics.
        self._source_mismatch: int = 0
        # ── Observability / diagnostics (read by the connectivity sensor) ──
        self._last_data_mono: float = 0.0   # monotonic ts of last decoded dp
        self._reconnect_count: int  = 0     # successful (re)connects after 1st
        self._last_error: str | None = None # last connection failure reason
        self._framing_errors: int   = 0     # cumulative frame desync events
        self._decoded_count: int    = 0     # cumulative decoded datapoints
        # Sliding-window rate snapshots: (monotonic_t, framing_errors,
        # decoded_count). Bounded by maxlen as a hard belt-and-suspenders cap
        # on top of age-based pruning.
        self._rate_samples: deque = deque(
            maxlen=(THROUGHPUT_WINDOW_S // RATE_SAMPLE_INTERVAL) + 5
        )
        self._rate_unsub = None
        # ── Coordinator-level persistence (survives HA restarts) ───────────
        # Seeds self._data with the last-known value of the status/modulation/
        # temperature datapoints that feed cop / electric_heater_on /
        # passive_cooling_on / heat_pump_active, so those derived calculations
        # don't sit blank waiting for CAN to re-broadcast an unchanged value.
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_state"
        )
        self._restored_dpids: set[int] = set()

    # ── Public properties ─────────────────────────────────────────────────

    @property
    def cop(self) -> float | None:
        """Live COP = heat output / total heat-pump power incl. pumps (v0.5.5).

        Heat: const.model_heat_kw (fit of the unit's own reported output).
        Power: heat_pump_total_kw, the same value the power sensors use, so COP
        and electricity can no longer disagree. 0.0 while the compressor is off,
        None while on/off or the generator temperature is unknown."""
        kw = self.heat_pump_total_kw
        if kw is None:
            return None
        if kw <= 0.0:
            return 0.0
        if self._data.get(DP_HEAT_GEN) is None:
            return None
        return round(model_heat_kw(*self._model_inputs()) / kw, 2)

    @property
    def heat_output_kw(self) -> float | None:
        """Heat behind `cop` (kW_th): 0 while off, None while unknown (v0.5.6)."""
        active = self.heat_pump_active
        if active is None:
            return None
        if not active:
            return 0.0
        if self._data.get(DP_HEAT_GEN) is None:
            return None
        return model_heat_kw(*self._model_inputs())

    @property
    def source_temp_c(self) -> float:
        """Source temperature anchor of the electrical model, °C (options).

        A tuning value fitted together with the model constants, not the real
        brine temperature (see const). Also the health index's source input."""
        try:
            return float(
                self._entry.options.get(CONF_SOURCE_TEMP, DEFAULT_SOURCE_TEMP_C)
            )
        except (TypeError, ValueError):
            return DEFAULT_SOURCE_TEMP_C

    # ── Measured brine temperature (v0.5.5, optional) ─────────────────────

    @property
    def brine_entity_id(self) -> str | None:
        """Configured brine inlet sensor, None when not used."""
        ent = self._entry.options.get(CONF_BRINE_ENTITY)
        return ent if isinstance(ent, str) and ent else None

    @property
    def brine_out_entity_id(self) -> str | None:
        """Configured brine outlet sensor (v0.5.6), None when not used."""
        ent = self._entry.options.get(CONF_BRINE_OUT_ENTITY)
        return ent if isinstance(ent, str) and ent else None

    @property
    def house_entity_id(self) -> str | None:
        """Configured house load sensor (v0.5.7), None = no calibration."""
        ent = self._entry.options.get(CONF_HOUSE_ENTITY)
        return ent if isinstance(ent, str) and ent else None

    @property
    def solar_entity_id(self) -> str | None:
        """Configured panel power sensor (v0.5.7), None when not used."""
        ent = self._entry.options.get(CONF_SOLAR_ENTITY)
        return ent if isinstance(ent, str) and ent else None

    def read_power_kw(self, ent: str | None, max_age_s: float | None = None) -> float | None:
        """Power sensor (W or kW) in kW; None if missing, silent for longer
        than max_age_s, or in another unit."""
        state = self.hass.states.get(ent) if ent else None
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        factor = {"W": 0.001, "kW": 1.0}.get(state.attributes.get("unit_of_measurement"))
        if factor is None or value != value or abs(value) == float("inf"):
            return None
        if (max_age_s is not None
                and time.time() - state.last_reported.timestamp() > max_age_s):
            return None
        return value * factor

    def read_brine_in_c(self) -> float | None:
        """Current inlet reading, not necessarily settled (see brine_settled)."""
        return self._read_brine_c(self.brine_entity_id)

    def read_brine_out_c(self) -> float | None:
        """Current outlet reading, not necessarily settled (see brine_settled)."""
        return self._read_brine_c(self.brine_out_entity_id)

    @property
    def brine_settled(self) -> bool:
        """Compressor running long enough for the pipe probes to have settled."""
        return (self.heat_pump_active is True
                and self._brine_active_since is not None
                and self._now() - self._brine_active_since >= BRINE_SETTLE_S)

    def _read_brine_c(self, ent: str | None) -> float | None:
        """Current sensor value in °C; None if missing, frozen or implausible."""
        state = self.hass.states.get(ent) if ent else None
        if state is None:
            return None
        try:
            value = float(state.state)      # 'unavailable'/'unknown' → ValueError
        except (TypeError, ValueError):
            return None
        if state.attributes.get("unit_of_measurement") == "°F":
            value = (value - 32.0) / 1.8
        # last_reported also moves when the same value is reported again
        # (last_updated does not), so a steady reading is not called frozen.
        if (time.time() - state.last_reported.timestamp()) > BRINE_STALE_S:
            return None
        if not BRINE_MIN_VALID_C <= value <= BRINE_MAX_VALID_C:   # also NaN
            return None
        return value

    def _update_brine(self) -> None:
        """Take over a settled brine reading. Called on every model input frame
        (every few seconds in the field), so no extra listener is needed."""
        now = self._now()
        if not self.heat_pump_active:
            self._brine_active_since = None
            return
        if self._brine_active_since is None:
            self._brine_active_since = now
        if now - self._brine_active_since < BRINE_SETTLE_S:
            return
        value = self.read_brine_in_c()
        if value is not None:
            self._brine_settled_c = value
            self._brine_settled_at = now

    @property
    def brine_used_c(self) -> float | None:
        """Settled brine temperature the model uses, None = no correction."""
        if (self.brine_entity_id is None or self._brine_settled_at is None
                or self._now() - self._brine_settled_at > BRINE_HOLD_S):
            return None
        return self._brine_settled_c

    @property
    def brine_correction_k(self) -> float:
        """Shift applied to the source anchor (K, ≤ 0; 0 without a sensor)."""
        value = self.brine_used_c
        return 0.0 if value is None else brine_correction_k(value)

    @property
    def brine_pump_kw(self) -> float:
        """Ground-loop (brine/source) circulation pump power, kW (options).

        Configured in watts; converted to kW here to compose with the
        kW-based power/energy maths. Negative/garbage values coerced to 0.
        """
        try:
            watts = float(
                self._entry.options.get(
                    CONF_BRINE_PUMP_POWER, DEFAULT_BRINE_PUMP_POWER_W
                )
            )
        except (TypeError, ValueError):
            watts = DEFAULT_BRINE_PUMP_POWER_W
        return max(0.0, watts) / 1000.0

    @property
    def heating_pump_kw(self) -> float:
        """Heating-circuit circulation pump power, kW (options)."""
        try:
            watts = float(
                self._entry.options.get(
                    CONF_HEATING_PUMP_POWER, DEFAULT_HEATING_PUMP_POWER_W
                )
            )
        except (TypeError, ValueError):
            watts = DEFAULT_HEATING_PUMP_POWER_W
        return max(0.0, watts) / 1000.0

    @property
    def standby_kw(self) -> float:
        """Baseline standby power (controller + valve actuator), kW (options).

        Always present whenever the unit is powered — added unconditionally
        wherever Total Electrical Power/Energy is computed, independent of
        heat-pump/DHW/cooling state.
        """
        try:
            watts = float(
                self._entry.options.get(CONF_STANDBY_POWER, DEFAULT_STANDBY_POWER_W)
            )
        except (TypeError, ValueError):
            watts = DEFAULT_STANDBY_POWER_W
        return max(0.0, watts) / 1000.0

    def _fresh(self, dp_id: int, max_age_s: float, grace: bool = False) -> bool:
        """v0.5.3: was this datapoint received within max_age_s?

        With ``grace``, a value without a receive time on this connection
        (restored at startup, or carried over a reconnect) counts as fresh
        during the first max_age_s after the connection came up — the window
        in which a live frame would normally have replaced it. Used for 20053
        only (keeps the v0.5.x startup behaviour); a restored modulation is
        never evidence of a running compressor."""
        now = self._now()
        rx = self._rx_at.get(dp_id)
        if rx is not None:
            return now - rx <= max_age_s
        return (grace and dp_id in self._data and self._connected_at is not None
                and now - self._connected_at <= max_age_s)

    @property
    def opmsg_fresh(self) -> bool:
        """v0.5.3: 20053 is current (received within OPMSG_FRESH_S)."""
        return self._fresh(DP_OPMSG, OPMSG_FRESH_S, grace=True)

    @property
    def heat_pump_active(self) -> bool | None:
        """True when the compressor is running.

        v0.5.0: primary source is the WEZ operating message (DpId 20053,
        1 = running), polled every ~75 s, matched the metered start/stop
        within ~1 min (92 of 93 starts in the field data).
        v0.5.2: a fresh 0 is overridden by a modulation frame > threshold
        that arrived ≥ OPMSG_OVERRIDE_GUARD_S after the live stop.
        v0.5.3: 20053 is only trusted while FRESH. The gateway can stop
        polling it (seen after a setpoint change in the vendor app): its last
        value then stays in memory for hours. Stale 20053 → on/off from the
        modulation (20052) while that is fresh; nothing fresh → off.
        v0.5.4: DpId 30 (live compressor modulation, polled every few
        seconds) decides first while fresh; the chain above is the fallback.
        None until any of the datapoints has been seen."""
        hp = self._hp_power_fresh_value
        if hp is not None:
            return hp > COMPRESSOR_RUNNING_MODULATION
        op = self._data.get(DP_OPMSG)
        if op is not None and self.opmsg_fresh:
            if int(op) == 1:
                return True
            return self._modulation_overrides_opmsg
        m = self._data.get(DP_MODULATION)
        if m is not None and self._fresh(DP_MODULATION, MODULATION_FRESH_S):
            return float(m) > COMPRESSOR_RUNNING_MODULATION
        if op is None and m is None and DP_HP_POWER not in self._data:
            return None
        return False

    @property
    def _hp_power_fresh_value(self) -> float | None:
        """v0.5.4: DpId 30 if received within HP_POWER_FRESH_S, else None.
        Not restored at startup (not persistent), so no grace window."""
        v = self._data.get(DP_HP_POWER)
        if v is None or not self._fresh(DP_HP_POWER, HP_POWER_FRESH_S):
            return None
        return float(v)

    @property
    def onoff_source(self) -> str:
        """v0.5.3: which evidence decides compressor on/off right now
        (diagnostics / sensor attribute). v0.5.4: 'heat_pump_power' first."""
        if self._hp_power_fresh_value is not None:
            return "heat_pump_power"
        op = self._data.get(DP_OPMSG)
        if op is not None and self.opmsg_fresh:
            if int(op) != 1 and self._modulation_overrides_opmsg:
                return "modulation_override"
            return "operating_message"
        m = self._data.get(DP_MODULATION)
        if m is not None and self._fresh(DP_MODULATION, MODULATION_FRESH_S):
            return "modulation"
        if op is None and m is None and DP_HP_POWER not in self._data:
            return "none"
        return "stale"

    @property
    def _modulation_overrides_opmsg(self) -> bool:
        """v0.5.2: compressor runs although 20053 says 0 (stuck message).

        True when a live modulation frame > threshold arrived at least
        OPMSG_OVERRIDE_GUARD_S after 20053 switched to 0, and no modulation
        frame at/below the threshold has arrived since. A normal stop sets
        _opmsg_off_at, so the stale modulation value seen right after it never
        counts. Heat output (29051) is deliberately NOT used: it holds its
        last value for a long time after a stop.

        Without a live 0-frame on the current connection (_opmsg_off_at None:
        value restored after a restart, or reconnect) there is no reference
        for the guard, so the override stays off — the v0.5.1 behaviour."""
        if self._mod_running_at is None or self._opmsg_off_at is None:
            return False
        return self._mod_running_at - self._opmsg_off_at >= OPMSG_OVERRIDE_GUARD_S

    @property
    def opmsg_overridden(self) -> bool:
        """True while the compressor counts as running although 20053 says
        0 — by the v0.5.2 override (fresh 0) or the v0.5.3 modulation fallback
        (stale 20053). Diagnostics / sensor attribute."""
        op = self._data.get(DP_OPMSG)
        return op is not None and int(op) != 1 and bool(self.heat_pump_active)

    def _now(self) -> float:
        """Monotonic clock; separate method so tests and replays can inject time."""
        return time.monotonic()

    def _reset_compressor_evidence(self) -> None:
        """v0.5.2: forget override timing when the stream drops. Frames that
        arrive right after a (re)connect may repeat cached values, so the
        guard restarts from the next live 20053 frame."""
        self._opmsg_off_at = None
        self._mod_running_at = None
        self._rx_at.clear()            # v0.5.3: nothing is fresh any more
        self._connected_at = None
        self._was_active = None        # run start unknown after a gap
        self._run_started_at = None
        self._brine_active_since = None   # v0.5.5: settle again after a gap

    def _track_compressor_evidence(self, dp_id: int, value: Any) -> None:
        """v0.5.2: record timing of 20053 off-switches and modulation frames.
        Must run BEFORE the new value is stored (needs the previous 20053)."""
        if dp_id == DP_OPMSG:
            prev = self._data.get(DP_OPMSG)
            if int(value) != 1 and (self._opmsg_off_at is None
                                    or prev is None or int(prev) == 1):
                self._opmsg_off_at = self._now()
        elif dp_id == DP_MODULATION:
            if float(value) > COMPRESSOR_RUNNING_MODULATION:
                self._mod_running_at = self._now()
            else:
                self._mod_running_at = None

    @property
    def heat_pump_total_kw(self) -> float | None:
        """Physics-model total heat-pump draw INCLUDING pumps (kW), v0.5.0.

        Q_th from modulation, COP from the lift brine → heat generator (see
        const.model_elec_kw). Modulation: space heating uses the last polled
        value (≥ 30 %, also covering the first minutes of a run before the
        next 15-min poll); DHW derives it from T_gen via the observed
        controller curve, because it falls continuously between polls.
        0 when the compressor is off; None while on/off is unknown."""
        kw = self.heat_pump_reference_kw
        if not kw:
            return kw                   # None = unknown, 0.0 = off
        return kw * self.calibration_factor

    @property
    def heat_pump_reference_kw(self) -> float | None:
        """Model power without the automatic correction (v0.5.7). The house
        meter is always compared with this value, see calibration.py."""
        active = self.heat_pump_active
        if active is None:
            return None
        if not active:
            return 0.0
        # v0.5.5: anchor shifted by the measured brine (0 without a sensor)
        return model_elec_kw(*self._model_inputs(),
                             self.source_temp_c + self.brine_correction_k)

    @property
    def calibration_factor(self) -> float:
        """Automatic correction right now (v0.5.7). Exactly 1.0 in watch mode."""
        tracker = getattr(self, "calibration_tracker", None)
        if tracker is None or not tracker.correcting:
            return 1.0
        return tracker.factor(self.compressor_on_dhw, self._model_inputs()[0])

    @property
    def heat_pump_total_uncorrected_kw(self) -> float | None:
        """Model power without the brine and the automatic correction, so both
        can be judged against a meter. Attribute / diagnostics (v0.5.5)."""
        active = self.heat_pump_active
        if active is None:
            return None
        if not active:
            return 0.0
        return model_elec_kw(*self._model_inputs(), self.source_temp_c)

    def _model_inputs(self) -> tuple[float, float]:
        """(modulation, T_gen) for the running compressor. Live DpId 30 first
        (v0.5.4), else the DHW controller curve or the space-heating value."""
        dhw = self.compressor_on_dhw    # v0.5.1: regime, not status alone
        t_gen_raw = self._data.get(DP_HEAT_GEN)
        t_gen = float(t_gen_raw) if t_gen_raw is not None else (50.0 if dhw else 30.0)
        live = self._hp_power_fresh_value
        if live is not None:
            return live, t_gen
        if dhw:
            return interp_curve(t_gen, DHW_MODULATION_CURVE), t_gen
        return self._sh_modulation(), t_gen

    @property
    def model_modulation(self) -> float | None:
        """v0.5.4: modulation the model uses right now (diagnostics); None
        while the compressor is off or on/off is unknown."""
        if not self.heat_pump_active:
            return None
        return self._model_inputs()[0]

    def _sh_modulation(self) -> float:
        """Space-heating modulation for the model (v0.5.3).

        20052 is polled only every ~15 min. Until the first poll of a run the
        stored value belongs to the previous run or the stop (0 → floor 30 %),
        which read 19 % low over those minutes in the field data. Use the
        first polled modulation of the previous space-heating run instead
        (−7 %, lowest per-run error of the priors tested). Unknown run start
        (after a restart/reconnect) → stored value, as before."""
        m = self._data.get(DP_MODULATION)
        rx = self._rx_at.get(DP_MODULATION)
        if (self._run_started_at is not None and self._sh_mod_prior is not None
                and (rx is None or rx < self._run_started_at)):
            return self._sh_mod_prior
        return float(m or MODEL_MIN_MODULATION)

    @property
    def _dhw_handover(self) -> bool:
        """Compressor phase of the current DHW charge is over (v0.5.1).

        Latched hand-over. Fallback only when this charge's compressor phase
        was NOT observed live (restart mid-charge): a tank at
        ≥ HEATER_LATCH_FALLBACK_DHW, which the compressor only reaches at the
        very end of its phase. If the phase was observed, the latch decides."""
        if self._dhw_handover_done:
            return True
        if self._dhw_compressor_ran:
            return False
        tank = self._data.get(DP_DHW_ACTUAL)
        return tank is not None and float(tank) >= HEATER_LATCH_FALLBACK_DHW

    @property
    def compressor_on_dhw(self) -> bool:
        """True when the running compressor is charging the DHW tank (v0.5.1).

        DHW if T_gen ≥ DHW_REGIME_MIN_TGEN (catches the ~10 min status lag on
        a heating→DHW switch), or while the DHW status is 8 and the compressor
        has not yet handed over. After the hand-over on a boost charge, a
        running compressor with a cool generator is heating the house while
        the heater finishes the tank (pattern seen on metered boost charges)."""
        if not self.heat_pump_active:
            return False
        t_gen = self._data.get(DP_HEAT_GEN)
        if t_gen is not None and float(t_gen) >= DHW_REGIME_MIN_TGEN:
            return True
        return (self._data.get(DP_STATUS_WW) == DHW_STATUS_CHARGING
                and not self._dhw_handover)

    @property
    def compressor_elec_kw(self) -> float | None:
        """Compressor-only electrical power (kW), v0.5.0.

        Measured total minus the configured pump wattages, which the pump
        sensors add back while `pumps_active` — so Total Electrical Power
        equals the metered value regardless of the pump options."""
        total = self.heat_pump_total_kw
        if total is None:
            return None
        if total == 0.0:
            return 0.0
        return max(0.0, total - self.brine_pump_kw - self.heating_pump_kw)

    @property
    def model_in_range(self) -> bool:
        """False when space heating runs at a modulation above what the
        measured model was validated for (extrapolation — e.g. cold spells)."""
        if not self.heat_pump_active or self.compressor_on_dhw:
            return True
        m = self._data.get(DP_MODULATION)
        return m is None or float(m) <= SH_VALIDATED_MAX_MODULATION

    @property
    def pumps_active(self) -> bool | None:
        """True whenever the brine and heating-circuit pumps should be
        running: the compressor is active (heating/DHW) OR the heating
        circuit is in passive/free cooling. Both draw the ground-loop and
        heating-circuit pumps even though the compressor itself is idle
        during passive cooling — additive, not overlapping, with the
        COP-based heat-pump electrical term.

        None only when neither input has been seen yet, so an installation
        that hasn't reported either datapoint doesn't get coerced to "off".
        """
        hp = self.heat_pump_active
        cool = self.passive_cooling_on
        if hp is None and cool is None:
            return None
        return bool(hp) or bool(cool)

    @property
    def heating_pump_active(self) -> bool | None:
        """Heating-circuit pump running (v0.5.5): with the brine pump, and also
        in compressor pauses while the circuit has heating demand
        (DpId 2051 == 1). The brine pump stays on `pumps_active`; passive
        cooling is unchanged."""
        both = self.pumps_active
        if both:
            return True
        if self._data.get(DP_STATUS_HC) == HC_STATUS_HEATING:
            return True
        return both

    @property
    def heater_power_kw(self) -> float:
        """Rated power of the electric DHW heater in kW (from options)."""
        try:
            return float(
                self._entry.options.get(CONF_HEATER_POWER, DEFAULT_HEATER_POWER_KW)
            )
        except (TypeError, ValueError):
            return DEFAULT_HEATER_POWER_KW

    @property
    def cooling_power_kw(self) -> float:
        """Passive-cooling circulation power in kW.

        Configured in WATTS (CONF_COOLING_POWER); converted to kW here so it
        composes with the kW-based power/energy maths. Negative/garbage values
        are coerced to a safe default.
        """
        try:
            watts = float(
                self._entry.options.get(CONF_COOLING_POWER, DEFAULT_COOLING_POWER_W)
            )
        except (TypeError, ValueError):
            watts = DEFAULT_COOLING_POWER_W
        return max(0.0, watts) / 1000.0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_data_age(self) -> float | None:
        """Seconds since the last decoded datapoint, or None if never."""
        if self._last_data_mono == 0.0:
            return None
        return max(0.0, time.monotonic() - self._last_data_mono)

    @property
    def reconnect_count(self) -> int:
        """Number of successful reconnects since the integration loaded."""
        return self._reconnect_count

    @property
    def last_error(self) -> str | None:
        """Human-readable reason for the most recent connection failure."""
        return self._last_error

    @property
    def framing_errors(self) -> int:
        """Cumulative count of frame desync events (resyncs)."""
        return self._framing_errors

    @property
    def decoded_count(self) -> int:
        """Cumulative number of datapoints decoded since load (throughput)."""
        return self._decoded_count

    @property
    def decoded_rate_per_min(self) -> float | None:
        """Decoded datapoints per minute over a sliding 60-min window."""
        per_s = _windowed_rate(
            ((t, d) for (t, _e, d) in self._rate_samples),
            self._decoded_count, time.monotonic(),
            THROUGHPUT_WINDOW_S, RATE_MIN_ELAPSED_S,
        )
        return None if per_s is None else max(0.0, per_s * 60.0)

    @property
    def framing_error_rate_per_h(self) -> float | None:
        """Framing errors per hour over a sliding 15-min window."""
        per_s = _windowed_rate(
            ((t, e) for (t, e, _d) in self._rate_samples),
            self._framing_errors, time.monotonic(),
            ERROR_RATE_WINDOW_S, RATE_MIN_ELAPSED_S,
        )
        return None if per_s is None else max(0.0, per_s * 3600.0)

    def _sample_rates(self, now=None) -> None:
        """Append a rate snapshot and prune anything older than the longest
        window. Driven by a 60-s HA timer; also called once at start so the
        warm-up window begins immediately."""
        mono = time.monotonic()
        self._rate_samples.append(
            (mono, self._framing_errors, self._decoded_count)
        )
        cutoff = mono - THROUGHPUT_WINDOW_S
        while self._rate_samples and self._rate_samples[0][0] < cutoff:
            self._rate_samples.popleft()

    def diagnostics_snapshot(self) -> dict[str, Any]:
        """Structured health + last-seen-data snapshot for downloadable
        config-entry diagnostics. Host/IP is redacted by the caller."""
        named: dict[str, Any] = {}
        for dp_id, value in sorted(self._data.items()):
            desc = SENSOR_BY_DPID.get(dp_id)
            key = desc.key if desc is not None else f"dp_{dp_id}"
            named[key] = value
        return {
            "host": self._host,
            "port": self._port,
            "connection": {
                "connected": self._connected,
                "last_data_age_seconds": (
                    None if self.last_data_age is None
                    else round(self.last_data_age, 1)
                ),
                "reconnect_count": self._reconnect_count,
                "framing_errors": self._framing_errors,
                "decoded_count": self._decoded_count,
                "decoded_rate_per_min": self.decoded_rate_per_min,
                "framing_error_rate_per_h": self.framing_error_rate_per_h,
                "last_error": self._last_error,
            },
            "options": {
                "heater_power_kw": self.heater_power_kw,
                "cooling_power_w": round(self.cooling_power_kw * 1000.0, 1),
                "source_temp_c": self.source_temp_c,
                "brine_pump_power_w": round(self.brine_pump_kw * 1000.0, 1),
                "heating_pump_power_w": round(self.heating_pump_kw * 1000.0, 1),
                "standby_power_w": round(self.standby_kw * 1000.0, 1),
                "brine_temp_entity": self.brine_entity_id,
                "brine_out_temp_entity": self.brine_out_entity_id,
                "house_power_entity": self.house_entity_id,
                "solar_power_entity": self.solar_entity_id,
            },
            "derived": {
                "cop": self.cop,
                "electric_heater_on": self.electric_heater_on,
                "passive_cooling_on": self.passive_cooling_on,
                "heat_pump_active": self.heat_pump_active,
                "heat_pump_total_kw": self.heat_pump_total_kw,
                "compressor_elec_kw": self.compressor_elec_kw,
                "model_in_range": self.model_in_range,
                "dhw_compressor_ran": self._dhw_compressor_ran,
                "dhw_handover_done": self._dhw_handover_done,
                "compressor_on_dhw": self.compressor_on_dhw,
                "opmsg_overridden": self.opmsg_overridden,
                "onoff_source": self.onoff_source,
                "model_modulation": self.model_modulation,
                "sh_modulation_prior": self._sh_mod_prior,
                "input_age_s": {
                    str(d): (round(self._now() - self._rx_at[d], 1)
                             if d in self._rx_at else None)
                    for d in sorted(MODEL_INPUT_DPIDS)
                },
                "source_mismatch_frames": self._source_mismatch,
                "pumps_active": self.pumps_active,
                "heating_pump_active": self.heating_pump_active,
                "brine_used_c": self.brine_used_c,
                "brine_correction_k": self.brine_correction_k,
                "heat_pump_reference_kw": self.heat_pump_reference_kw,
                "calibration_factor": round(self.calibration_factor, 5),
                "heat_pump_total_uncorrected_kw":
                    self.heat_pump_total_uncorrected_kw,
            },
            "datapoints_seen": len(self._data),
            "last_values": named,
            "received_without_entity": {
                f"{fg}/{fn}/{dp}": {"last": v[0], "min": v[1], "max": v[2],
                                    "received": v[3], "changes": v[4]}
                for (fg, fn, dp), v in sorted(self._raw.items())
            },
        }

    @property
    def electric_heater_on(self) -> bool | None:
        """True when the Heizstab is active (derived — no direct DpId). v0.5.1.

        Calibrated on metered boosts (4.22–4.28 kW). ON when all of:
          1. DHW charging (status_ww == 8)
          2. setpoint ≥ HEATER_BOOST_MIN_SETPOINT (55 °C) — only the boost
             charge (62 °C) targets beyond what the heat pump reaches; normal
             47 °C charges never use the heater
          3. tank below setpoint
          4. the compressor has handed over (ran, then stopped, in this
             charge; restart fallback: tank ≥ 50 °C) — no false ON during the
             compressor ramp at charge start
          5. the compressor is NOT charging the tank right now
             (compressor_on_dhw). v0.5.1: it MAY be running for space heating
             — during the heating season the controller restarts it for the
             house while the heater finishes the tank (metered: heater +
             compressor ≈ 5.8–6.4 kW). v0.5.0 required the compressor off and
             dropped the heater for those 30–40 min (−18 % / −36 % per boost).
        """
        status_ww  = self._data.get(DP_STATUS_WW)
        dhw_actual = self._data.get(DP_DHW_ACTUAL)
        dhw_sp     = self._data.get(DP_DHW_SETPOINT)
        if None in (status_ww, dhw_actual, dhw_sp):
            return None
        if status_ww != DHW_STATUS_CHARGING:
            return False
        if dhw_sp < HEATER_BOOST_MIN_SETPOINT or dhw_actual >= dhw_sp:
            return False
        if not self._dhw_handover:
            return False
        return not self.compressor_on_dhw

    @property
    def passive_cooling_on(self) -> bool | None:
        """True when the heating circuit is in passive ("free") cooling mode.

        Direct read of Heating Circuit Status (DpId 2051 == 9). Returns None
        until that datapoint has been seen, so consumers can treat 'unknown'
        as 'not cooling' — installations without a cooling circuit therefore
        never regress the electrical totals.

        Passive cooling runs with the compressor OFF (only circulation pumps),
        so this power is additive to — and does not overlap with — the
        COP-based heat-pump electrical term (which is 0 when the compressor is
        idle).
        """
        status = self._data.get(DP_STATUS_HC)
        if status is None:
            return None
        return status == HC_STATUS_PASSIVE_COOLING

    def get_value(self, dp_id: int) -> Any:
        return self._data.get(dp_id)

    # ── Lifecycle ─────────────────────────────────────────────────────────

    async def _async_load_persisted(self) -> None:
        """Seed self._data from HA's Store, before any CAN frame has arrived.

        Runs during async_start(), which is awaited before the sensor
        platform is set up (see __init__.py), so by the time entities
        subscribe to dispatcher signals the coordinator already has last-known
        values ready to replay via async_replay_restored_signals(). A corrupt
        or missing store must never block startup — worst case is a cold
        start identical to today's behaviour.
        """
        try:
            stored = await self._store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Hoval CAN: could not load persisted state (%s) — starting cold",
                err,
            )
            return
        if not isinstance(stored, dict):
            return
        for key, value in stored.items():
            try:
                dp_id = int(key)
            except (TypeError, ValueError):
                continue
            if dp_id not in PERSISTENT_DPIDS or value is None:
                continue
            self._data[dp_id] = value
            self._restored_dpids.add(dp_id)
        if self._restored_dpids:
            _LOGGER.debug(
                "Hoval CAN: restored %d persisted datapoint(s) from storage",
                len(self._restored_dpids),
            )
            # Seed the edge-detected derived states too, so the first real
            # CAN update doesn't spuriously look like a transition.
            self._heater_on  = self.electric_heater_on
            self._cooling_on = self.passive_cooling_on

    def async_replay_restored_signals(self) -> None:
        """Fire dispatcher signals for datapoints seeded from storage.

        Call once from __init__.py, AFTER the sensor platform has been set up
        (entities are subscribed by then) but using values that were already
        loaded earlier in async_start(). This is what actually makes restored
        data show up immediately after a restart instead of waiting for the
        next CAN broadcast of an unchanged value.
        """
        for dp_id in self._restored_dpids:
            async_dispatcher_send(self.hass, self._dp_signal(dp_id))
        if self._restored_dpids & set(MODEL_INPUT_DPIDS):
            async_dispatcher_send(self.hass, self._heater_signal)
        if DP_STATUS_HC in self._restored_dpids or DP_STATUS_HP in self._restored_dpids:
            async_dispatcher_send(self.hass, self._cooling_signal)

    def _persist_snapshot(self) -> dict[str, Any]:
        return {
            str(dp_id): self._data[dp_id]
            for dp_id in PERSISTENT_DPIDS
            if dp_id in self._data
        }

    def _schedule_persist(self) -> None:
        self._store.async_delay_save(self._persist_snapshot, PERSIST_SAVE_DELAY_S)

    async def async_start(self) -> None:
        self._stop = False
        await self._async_load_persisted()
        # Use the config-entry's tracked background-task helper where available
        # (HA 2023.4+) so the task is owned by the entry and is reliably
        # cancelled on unload / HA shutdown. Fall back to a raw loop task on
        # older cores. A bare loop.create_task() would otherwise leak and emit
        # "Task was destroyed but it is pending" on shutdown.
        coro = self._connection_loop()
        name = f"hoval_can_{self._entry.entry_id}"
        if hasattr(self._entry, "async_create_background_task"):
            self._task = self._entry.async_create_background_task(
                self.hass, coro, name
            )
        else:  # pragma: no cover - legacy cores
            self._task = self.hass.loop.create_task(coro, name=name)
        # Seed the rate window now and sample every RATE_SAMPLE_INTERVAL.
        self._sample_rates()
        self._rate_unsub = async_track_time_interval(
            self.hass, self._sample_rates,
            timedelta(seconds=RATE_SAMPLE_INTERVAL),
        )

    async def async_stop(self) -> None:
        self._stop = True
        if self._rate_unsub:
            self._rate_unsub()
            self._rate_unsub = None
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    # ── Connection loop ───────────────────────────────────────────────────

    async def _connection_loop(self) -> None:
        delay = RECONNECT_DELAY
        while not self._stop:
            try:
                await self._connect_and_read()
                # Clean return (only on stop) — no backoff needed.
                delay = RECONNECT_DELAY
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                if self._stop:
                    return
                self._set_connected(False)
                reason = f"{type(exc).__name__}: {exc}"
                # Log the first failure of an outage at WARNING; demote the
                # repeats to DEBUG so a long outage cannot flood the log, then
                # announce recovery once we reconnect.
                if reason != self._last_error:
                    _LOGGER.warning(
                        "Hoval CAN: connection to %s lost (%s) — retrying "
                        "(backoff up to %ds)", self._host, reason,
                        RECONNECT_DELAY_MAX,
                    )
                else:
                    _LOGGER.debug(
                        "Hoval CAN: still down (%s) — retry in %.0fs",
                        reason, delay,
                    )
                self._last_error = reason
                # Exponential backoff with full jitter, capped.
                sleep_for = min(delay, RECONNECT_DELAY_MAX)
                sleep_for = random.uniform(RECONNECT_DELAY, sleep_for) \
                    if sleep_for > RECONNECT_DELAY else RECONNECT_DELAY
                await asyncio.sleep(sleep_for)
                delay = min(delay * RECONNECT_BACKOFF, RECONNECT_DELAY_MAX)

    async def _connect_and_read(self) -> None:
        _LOGGER.info("Hoval CAN: connecting to %s:%d …", self._host, self._port)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port), timeout=10
        )
        _enable_keepalive(writer)
        was_down = self._last_error is not None
        self._last_error = None
        self._last_data_mono = time.monotonic()  # grace period from connect
        if was_down:
            self._reconnect_count += 1
            _LOGGER.info(
                "Hoval CAN: reconnected to %s (reconnect #%d).",
                self._host, self._reconnect_count,
            )
        else:
            _LOGGER.info("Hoval CAN: connected.")
        self._set_connected(True)
        buf = b""
        last_rx = time.monotonic()   # byte-level watchdog
        try:
            while not self._stop:
                now = time.monotonic()
                # Data-level watchdog: socket alive and maybe even streaming
                # bytes, but no decodable datapoint for DATA_STALE_TIMEOUT
                # (corruption / protocol desync). Bytes alone would fool the
                # byte-level watchdog below, so this guard runs every loop.
                if now - self._last_data_mono >= DATA_STALE_TIMEOUT:
                    raise ConnectionError(
                        f"No decodable data for {DATA_STALE_TIMEOUT}s "
                        "— stream desynced"
                    )
                try:
                    chunk = await asyncio.wait_for(
                        reader.read(4096), timeout=float(FRAME_TIMEOUT)
                    )
                except asyncio.TimeoutError:
                    # Byte-level watchdog: a read timeout is NOT normal here
                    # (frames arrive ~2 s apart). Prolonged silence means a
                    # half-open socket (gateway reboot / Wi-Fi drop with no
                    # FIN/RST). Force a reconnect rather than spin forever and
                    # silently freeze every sensor.
                    if time.monotonic() - last_rx >= STALE_TIMEOUT:
                        raise ConnectionError(
                            f"No bytes for {STALE_TIMEOUT}s — socket half-open"
                        )
                    continue
                if not chunk:
                    raise ConnectionError("Device closed connection")
                last_rx = time.monotonic()
                buf += chunk
                buf = self._consume_frames(buf)
                # RX buffer hard cap: if no frame can be extracted the tail
                # must not grow without bound (memory-exhaustion guard).
                if len(buf) > MAX_RX_BUFFER:
                    _LOGGER.warning(
                        "Hoval CAN: RX buffer exceeded %d bytes without a valid "
                        "frame — discarding to resync.", MAX_RX_BUFFER,
                    )
                    buf = buf[-RX_RESYNC_KEEP:]
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._set_connected(False)

    # ── Frame handling ────────────────────────────────────────────────────

    # Fixed header geometry of a frame body (the bytes between FRAME_SEP and
    # FRAME_END):  [3B hdr][2B unit][1B cmd][2B group][2B dp_id][value]
    _HDR_LEN = 10   # bytes before the value field

    def _value_field_len(self, cmd: int, dp_id: int) -> int | None:
        """Byte length of the value field for a frame, or None if unknown.

        Known fixed-width frames can be parsed by length, which lets us verify
        the FF 02 end-marker lands exactly where expected — so a value byte
        equal to FF 01 / FF 02 can never mis-frame a monitored datapoint.
        Returns None for variable-length (STR) or unmapped datapoints, which
        fall back to end-marker scanning.
        """
        if cmd == CMD_READ_RESP_LE:
            return 3            # 1 skipped byte (0x00) + 2 data bytes
        if cmd == CMD_READ_RESP_BE:
            return _BE_VLEN.get(dp_id)   # None for STR / unmapped (v0.3.2)
        return None

    def _consume_frames(self, buf: bytes) -> bytes:
        """Extract and dispatch every complete frame in ``buf``.

        Returns the unconsumed remainder (to be prepended to the next read).
        Length-aware for known fixed-width datapoints (FF 02 position is
        validated); end-marker scanning for variable/unknown frames. A frame
        whose end-marker is not where the length predicts is treated as a
        desync: we count it and resync to the next start marker. This is the
        ICS-critical property — a monitored sensor is never updated from a
        mis-delimited frame; at worst a sample is dropped.
        """
        i = 0
        n = len(buf)
        seplen = len(FRAME_SEP)
        endlen = len(FRAME_END)
        while True:
            start = buf.find(FRAME_SEP, i)
            if start < 0:
                # No start marker left. Keep a short tail in case a marker is
                # split across reads.
                return buf[max(i, n - (seplen - 1)):]
            content = start + seplen
            if n - content < self._HDR_LEN:
                return buf[start:]          # header incomplete — wait for more

            cmd   = buf[content + 5]
            dp_id = struct.unpack(">H", buf[content + 8:content + 10])[0]
            vlen  = self._value_field_len(cmd, dp_id)

            if vlen is not None:
                end_pos = content + self._HDR_LEN + vlen
                if n - end_pos < endlen:
                    return buf[start:]      # value/end-marker incomplete — wait
                if buf[end_pos:end_pos + endlen] == FRAME_END:
                    self._handle_frame(buf[content:end_pos])
                    i = end_pos + endlen
                    continue
                # End-marker absent where the length predicts → desync.
                self._framing_errors += 1
                i = content                 # resync: search past this marker
                continue

            # Unknown / variable-length: scan for the end marker.
            end = buf.find(FRAME_END, content + self._HDR_LEN)
            if end < 0:
                return buf[start:]          # incomplete — wait for more
            self._handle_frame(buf[content:end])
            i = end + endlen

    def _handle_frame(self, data: bytes) -> None:
        # ``data`` is one frame body (header + value), already delimited and
        # stripped of the FF 01 / FF 02 markers by _consume_frames. It must NOT
        # be trimmed again here: a value field may legitimately end in 0xFF 0x02
        # and trimming would corrupt it.
        s = data
        if len(s) < 10:
            return

        cmd   = s[5]
        group = struct.unpack(">H", s[6:8])[0]
        dp_id = struct.unpack(">H", s[8:10])[0]
        val   = s[10:]
        if cmd == CMD_READ_RESP_BE:
            self._note_raw((group >> 8) & 0x7F, group & 0xFF, dp_id, val)

        if cmd == CMD_READ_RESP_LE:
            if not (group & 0x8000):
                return
            if len(val) < 3 or val[0] != 0x00:
                return
            val = val[1:3]
            little_endian = True
        elif cmd == CMD_READ_RESP_BE:
            if group in SCHEDULE_GROUPS:
                # v0.5.3: group 60/254 also carries DpIds 30 and 34; let a
                # datapoint through only if it declares exactly this source.
                sdesc = SENSOR_BY_DPID.get(dp_id)
                if sdesc is None or sdesc.source != (group >> 8, group & 0xFF):
                    return
            little_endian = False
        else:
            return

        if 64000 <= dp_id <= 64050:
            return

        desc = SENSOR_BY_DPID.get(dp_id)
        if desc is None:
            return
        # v0.5.0: the group field is (function group << 8 | function number).
        # Several units broadcast the same DpId (e.g. 29051 from heating
        # circuit, DHW and heat pump) — keep only the declared source.
        if desc.source is not None:
            g = group & 0x7FFF
            if (g >> 8, g & 0xFF) != desc.source:
                self._source_mismatch += 1
                return

        if desc.typename == "STR":
            try:
                txt = val.decode("latin-1")
                if len(txt) >= 1 and all(32 <= ord(c) < 127 for c in txt):
                    self._update_dp(dp_id, txt)
            except (UnicodeDecodeError, AttributeError):
                pass
            return

        value = _decode_numeric(val, desc.typename, desc.decimal, little_endian)
        if value is not None:
            self._update_dp(dp_id, value)

    def _note_raw(self, fg: int, fn: int, dp_id: int, val: bytes) -> None:
        """Keep the last number of values that have no entity (v0.5.8), so new
        ones are found in the diagnostics without a separate recording. Texts and
        long values are left out: they can contain names or serial numbers."""
        if fg not in RAW_GROUPS or len(val) not in (1, 2, 4) or dp_id >= 64000:
            return
        desc = SENSOR_BY_DPID.get(dp_id)
        if desc is not None and (desc.source is None or desc.source == (fg, fn)):
            return
        value = int.from_bytes(val, "big", signed=len(val) == 2)
        old = self._raw.get((fg, fn, dp_id))
        if old is None:
            if len(self._raw) < RAW_MAX_KEYS:
                self._raw[(fg, fn, dp_id)] = [value, value, value, 1, 0]
            return
        old[4] += int(value != old[0])
        old[0], old[1], old[2] = value, min(old[1], value), max(old[2], value)
        old[3] += 1

    def raw_value(self, key: tuple[int, int, int]) -> int | None:
        """Last raw number of a value without an entity."""
        found = self._raw.get(key)
        return None if found is None else found[0]

    def age_s(self, dp_id: int) -> float | None:
        """Seconds since a datapoint was received; None = not since the start."""
        at = self._rx_at.get(dp_id)
        return None if at is None else self._now() - at

    def is_restored(self, dp_id: int) -> bool:
        """True if this dp_id's value was seeded from the Store at startup
        and has NOT yet been refreshed by a live CAN frame (v0.3.3).

        get_value() deliberately cannot distinguish the two — restored
        values exist precisely so the derived power sensors resolve
        immediately after a restart. Consumers that *integrate* over time
        (the health model) must not treat a seeded value as an observation,
        so they ask here. Always False once a live frame has arrived for
        that dp_id, and False for every dp_id outside PERSISTENT_DPIDS.
        """
        return dp_id in self._restored_dpids

    def _dp_signal(self, dp_id: int) -> str:
        """Memoised dp_signal string (hot path — one call per decoded frame)."""
        sig = self._dp_signal_cache.get(dp_id)
        if sig is None:
            sig = self._dp_signal_cache[dp_id] = dp_signal(self._entry_id, dp_id)
        return sig

    def _update_dp(self, dp_id: int, value: Any) -> None:
        if dp_id in (DP_OPMSG, DP_MODULATION):
            self._track_compressor_evidence(dp_id, value)   # v0.5.2
        self._data[dp_id] = value
        self._rx_at[dp_id] = self._now()                    # v0.5.3
        self._last_data_mono = time.monotonic()   # feeds the data watchdog
        self._decoded_count += 1
        async_dispatcher_send(self.hass, self._dp_signal(dp_id))

        if dp_id in PERSISTENT_DPIDS:
            # Live data always takes precedence over anything restored; a
            # fresh value here simply overwrites the seeded one in self._data
            # (already done above) and refreshes what gets persisted next.
            self._restored_dpids.discard(dp_id)
            self._schedule_persist()

        if dp_id in MODEL_INPUT_DPIDS:
            self._update_run_state(dp_id, value)            # v0.5.3
            self._update_brine()                            # v0.5.5
            self._update_dhw_latch()
            new_state = self.electric_heater_on
            if new_state != self._heater_on:
                self._heater_on = new_state
                async_dispatcher_send(self.hass, self._heater_signal)

        if dp_id == DP_STATUS_HC:
            new_cooling = self.passive_cooling_on
            if new_cooling != self._cooling_on:
                self._cooling_on = new_cooling
                async_dispatcher_send(self.hass, self._cooling_signal)

    def _update_run_state(self, dp_id: int, value: Any) -> None:
        """v0.5.3: run-start tracking for the modulation prior, and a warning
        when 20053 has gone silent while other model inputs keep arriving."""
        active = bool(self.heat_pump_active)
        if active and self._was_active is False:
            # receive time of the frame that revealed the start, so that a
            # modulation frame which itself starts the run counts as fresh
            self._run_started_at = self._rx_at.get(dp_id, self._now())
            self._run_mod_seen = False
        elif not active:
            self._run_started_at = None
        self._was_active = active
        if (dp_id == DP_MODULATION and active and not self._run_mod_seen
                and self._run_started_at is not None
                and float(value) > COMPRESSOR_RUNNING_MODULATION
                and not self.compressor_on_dhw):
            self._sh_mod_prior = float(value)
            self._run_mod_seen = True
        if DP_OPMSG in self._data or DP_OPMSG in self._rx_at:
            rx = self._rx_at.get(DP_OPMSG)
            ref = rx if rx is not None else self._connected_at
            if (ref is not None and self._now() - ref > OPMSG_STALE_WARN_S
                    and self._hp_power_fresh_value is None):   # v0.5.4
                if not self._opmsg_stale_warned:
                    self._opmsg_stale_warned = True
                    _LOGGER.warning(
                        "Hoval CAN: operating message (DpId 20053) not received "
                        "for %.0f min and DpId 30 is not fresh either — the "
                        "gateway stopped polling them; compressor on/off now "
                        "follows the modulation (20052).",
                        (self._now() - ref) / 60.0)
            elif self._opmsg_stale_warned and rx is not None:
                self._opmsg_stale_warned = False
                _LOGGER.info("Hoval CAN: operating message (DpId 20053) received again.")

    def _update_dhw_latch(self) -> None:
        """Maintain the per-charge latches (v0.5.0 'ran', v0.5.1 'hand-over')."""
        # 'ran' counts only compressor operation FOR THE TANK: after a restart
        # mid-boost the compressor may be heating the house, which must not
        # disable the restart fallback in _dhw_handover.
        if self._data.get(DP_STATUS_WW) != DHW_STATUS_CHARGING:
            self._dhw_compressor_ran = False
            self._dhw_handover_done = False
        elif self.heat_pump_active:
            if self.compressor_on_dhw:
                self._dhw_compressor_ran = True
        elif self._dhw_compressor_ran:
            self._dhw_handover_done = True

    def _set_connected(self, state: bool) -> None:
        if not state:
            self._reset_compressor_evidence()   # v0.5.2
        elif not self._connected:
            self._connected_at = self._now()    # v0.5.3: freshness grace
        if state != self._connected:
            self._connected = state
            async_dispatcher_send(self.hass, self._connection_signal)


# ── Numeric decoder (module-level for clarity) ────────────────────────────

def _enable_keepalive(writer: asyncio.StreamWriter) -> None:
    """Enable (and, on Linux, tune) TCP keep-alive on the open socket.

    Defense in depth alongside the application-level watchdog: lets the OS
    detect a vanished peer instead of relying on the ~2 h kernel default.
    Silently degrades on platforms that lack the per-socket tuning options.
    """
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    for opt_name, value in (
        ("TCP_KEEPIDLE", TCP_KEEPALIVE_IDLE),
        ("TCP_KEEPINTVL", TCP_KEEPALIVE_INTERVAL),
        ("TCP_KEEPCNT", TCP_KEEPALIVE_COUNT),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
            except OSError:
                pass


def _decode_numeric(
    raw: bytes, typename: str, decimal: int, little_endian: bool = False
) -> float | int | None:
    nb = TBYTES.get(typename, 0)
    if nb == 0 or len(raw) < nb:
        return None
    raw = raw[:nb]
    if raw == bytes([0xFF] * nb):
        return None
    fmt = STRUCT_FMT.get(typename)
    if fmt is None:
        return None
    v = struct.unpack(("<" if little_endian else ">") + fmt, raw)[0]
    if v in NULL_SENTINELS.get(typename, set()):
        return None
    return round(v / 10**decimal, decimal) if decimal > 0 else v
