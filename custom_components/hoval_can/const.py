"""Constants for the Hoval CAN integration."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory

DOMAIN = "hoval_can"
DEFAULT_PORT      = 3113
RECONNECT_DELAY   = 10    # s between reconnect attempts (initial / floor)
RECONNECT_DELAY_MAX = 120 # s — cap for exponential reconnect backoff
RECONNECT_BACKOFF = 2.0   # exponential growth factor between attempts
FRAME_TIMEOUT     = 15    # s per read() poll — how often the watchdog wakes up
STALE_TIMEOUT     = 90    # s without ANY received bytes → force reconnect
                          # (frames normally arrive ~2 s apart; 90 s is well
                          #  beyond any legitimate quiet period)
DATA_STALE_TIMEOUT = 300  # s without a DECODABLE datapoint → force reconnect.
                          # Catches a socket that is alive and streaming bytes
                          # but no longer yielding usable frames (corruption /
                          # protocol desync) — bytes alone would fool the
                          # byte-level watchdog above.

# ── RX framing safety ──────────────────────────────────────────────────────
# Frames are tens of bytes and the separator recurs ~every 2 s, so the working
# buffer stays small. If the separator never appears (garbage / desync) the
# buffer must not grow without bound — that would be a memory-exhaustion DoS.
MAX_RX_BUFFER  = 65536    # bytes — hard cap on the un-split RX buffer
RX_RESYNC_KEEP = 1024     # bytes retained after an overflow to allow resync

# ── Windowed telemetry rates (sliding window over periodic snapshots) ───────
# A bounded ring of (timestamp, framing_errors, decoded_count) snapshots taken
# every RATE_SAMPLE_INTERVAL feeds two derived rates. Cumulative counters are
# retained underneath for exporters / HA's own Derivative & Statistics helpers.
RATE_SAMPLE_INTERVAL  = 60     # s between rate snapshots
THROUGHPUT_WINDOW_S   = 3600   # s (60 min) window for decoded-datapoints/min
ERROR_RATE_WINDOW_S   = 900    # s (15 min) window for framing-errors/hour
RATE_MIN_ELAPSED_S    = 120    # s minimum span before a rate is reported
                               # (else None/"unknown" during warm-up)

# ── TCP keep-alive (defense in depth: lets the OS surface a dead peer) ──────
# asyncio.open_connection() does NOT enable SO_KEEPALIVE by default, so a
# half-open connection (gateway reboot / Wi-Fi drop with no FIN/RST) would
# otherwise rely on the kernel default of ~2 h. These tune it aggressively.
TCP_KEEPALIVE_IDLE     = 30   # s idle before first keepalive probe
TCP_KEEPALIVE_INTERVAL = 10   # s between probes
TCP_KEEPALIVE_COUNT    = 3    # failed probes before the socket is declared dead

# ── Configurable options ───────────────────────────────────────────────────
# COP is calculated dynamically from live sensor data — not user-configurable.
CONF_HEATER_POWER     = "heater_power_kw"
DEFAULT_HEATER_POWER_KW: float = 3.0   # Rated power of the electric DHW heater
HEATER_POWER_MIN      = 0.5            # kW
HEATER_POWER_MAX      = 12.0           # kW  (dual-element upper bound)

# Passive ("free"/natural) cooling: the compressor is OFF and only the
# circulation pump(s) run, so the draw is small and roughly constant. Configured
# in WATTS (not kW) to match the small magnitudes involved.
# NOTE: superseded as a Total Electrical Power/Energy input by the more
# granular CONF_BRINE_PUMP_POWER + CONF_HEATING_PUMP_POWER below (same
# physical pumps, modelled per-component instead of as one lump estimate).
# Kept configurable and still displayed on its own entity so existing history
# is not lost; see HovalPassiveCoolingPowerSensor.
CONF_COOLING_POWER       = "cooling_power_w"
DEFAULT_COOLING_POWER_W: float = 100.0  # W — typical circulation-pump draw
COOLING_POWER_MIN        = 0.0          # W
COOLING_POWER_MAX        = 500.0        # W

# Source temperature ANCHOR of the electrical model. Fitted together with
# MODEL_ETA / MODEL_APPROACH_K, so it is a tuning value, not a thermometer
# reading: entering the real brine temperature makes the power read too high.
# A measured brine temperature goes into CONF_BRINE_ENTITY (v0.5.5). Also used
# by the health index (constant on purpose, keeps its baseline comparable).
CONF_SOURCE_TEMP             = "source_temp_c"
DEFAULT_SOURCE_TEMP_C: float = 16.5     # °C
SOURCE_TEMP_MIN              = -5.0     # °C
SOURCE_TEMP_MAX              = 25.0     # °C

# Optional measured brine temperature (v0.5.5): any Home Assistant temperature
# sensor on the line coming FROM the borehole. Empty = not used. It never
# replaces CONF_SOURCE_TEMP (a model anchor, fitted together with MODEL_*), it
# only shifts it — see the BRINE_* constants and brine_correction_k().
CONF_BRINE_ENTITY = "brine_temp_entity"
# Optional sensor on the line going BACK to the borehole (v0.5.6). Only used for
# the monthly figures, never by the electrical model.
CONF_BRINE_OUT_ENTITY = "brine_out_temp_entity"

# Ground-loop (brine/source) circulation pump. Per Hoval's own spec sheet this
# is "je eine drehzahlregulierte Hocheffizienzpumpe heizungs- bzw. soleseitig"
# — i.e. the SAME class of speed-regulated high-efficiency circulator as the
# heating-circuit pump, not a separate high-draw unit. Default set close to
# the heating pump's own default as a result; treat as an estimate until
# measured/confirmed against the actual brine-pump nameplate.
CONF_BRINE_PUMP_POWER             = "brine_pump_power_w"
DEFAULT_BRINE_PUMP_POWER_W: float = 30.0   # W
BRINE_PUMP_POWER_MIN              = 0.0    # W
BRINE_PUMP_POWER_MAX              = 200.0  # W

# Heating-circuit circulation pump. Nameplate (Hoval-branded, Imax 0.44 A,
# 4-40 W dynamic/electronic regulation range) — default is the median of that
# range.
CONF_HEATING_PUMP_POWER             = "heating_pump_power_w"
DEFAULT_HEATING_PUMP_POWER_W: float = 20.0  # W
HEATING_PUMP_POWER_MIN              = 0.0   # W
HEATING_PUMP_POWER_MAX              = 100.0 # W

# Baseline standby draw: TopTronic E controller electronics, idle sensors, and
# the Siemens GLB341.9E 3-way valve actuator (nameplate: 1.9 W / 5.8 VA).
# Always present whenever the unit is powered, independent of heat-pump/DHW/
# cooling state.
CONF_STANDBY_POWER             = "standby_power_w"
DEFAULT_STANDBY_POWER_W: float = 12.0  # W
STANDBY_POWER_MIN              = 0.0   # W
STANDBY_POWER_MAX              = 100.0 # W

# ── CAN-BUS protocol ──────────────────────────────────────────────────────
FRAME_SEP = b"\xff\x01"
FRAME_END = b"\xff\x02"

CMD_READ_RESP_BE = 0x42   # Big-endian response    ← data
CMD_READ_RESP_LE = 0x62   # Little-endian response ← data (room display)

SCHEDULE_GROUPS = {15614, 15922, 15923, 15924}

# ── Type system ───────────────────────────────────────────────────────────
TBYTES: dict[str, int] = {
    "U8": 1, "S8": 1,
    "U16": 2, "S16": 2, "LIST": 2,
    "U32": 4, "S32": 4,
    "S64": 8,
}

STRUCT_FMT: dict[str, str] = {
    "U8": "B", "S8": "b",
    "U16": "H", "S16": "h", "LIST": "H",
    "U32": "I", "S32": "i",
    "S64": "q",
}

NULL_SENTINELS: dict[str, set] = {
    "S8":  {-128},
    "U16": {0x8000},
    "S16": {-32768},
    "U32": {0x80000000, 0xFFFFFFFF},
    "S32": {-2147483648},
    "S64": {-9223372036854775808},
}

# ── Electric heater detection ──────────────────────────────────────────────
HEATER_DETECTION_MARGIN: float = 5.0   # °C

# Compressor is considered "running" above this modulation (%). Used by the
# electric-heater detection: under DHW priority a running compressor is itself
# charging the tank, so the Heizstab is treated as off while modulation exceeds
# this value. The Heizstab is only detected once the compressor has stopped.
COMPRESSOR_RUNNING_MODULATION: float = 1.0   # %

# Key DatapointIds
DP_DHW_ACTUAL      = 4       # Warmwasser-Ist        S16 dec=1 °C
DP_DHW_SETPOINT    = 1004    # Warmwasser-Soll       S16 dec=1 °C
DP_STATUS_WW       = 2052    # Status WW             U8  (8 = charging)
DP_OUTDOOR_TEMP    = 0       # Outdoor Temperature       S16 dec=1 °C
DP_STATUS_HC       = 2051    # Heating Circuit Status U8 (9 = passive cooling)
DP_STATUS_HP       = 2053    # Heat Pump Status        U8
DP_HEAT_GEN        = 7       # Wärmeerzeuger-Ist     S16 dec=1 °C  ← model input
DP_THERMAL_POWER   = 29051   # Current Heating Power U32 dec=1 kW
DP_MODULATION      = 20052   # Compressor Modulation U8  %         ← model input
DP_FLOW_TEMP       = 2       # Vorlauf-Ist           S16 dec=1 °C  ← health T_sink
DP_WEZ_ELEC_TOTAL  = 23009   # Hardware lifetime electricity  U32 dec=3 MWh
DP_WEZ_CYCLES      = 2080    # WEZ Switch Cycles     U32 counter   ← health input
DP_HEATING_PROGRAM = 502     # Active Heating Program STR          ← health gate

DP_OPMSG           = 20053   # WEZ operating message U8 (1 = compressor running)
DP_RETURN_TEMP     = 8       # return temperature, S16 dec=1 °C (entity key: power_limit)
DP_HP_POWER        = 30      # Heat Pump Power U8 % (60/254) = live compressor
                             # modulation, polled every few seconds (v0.5.4)
                             # polled by the gateway every ~75 s ← v0.5.0 on/off source

DHW_STATUS_CHARGING = 8
HC_STATUS_PASSIVE_COOLING = 9   # status_heating_circuit value for passive cooling
HC_STATUS_HEATING = 1   # v0.5.5: heating demand — circuit pump runs, also in
                        # compressor pauses (metered step ~50 W)

# ── Measured electrical model (v0.5.0) ──────────────────────────────────────
# Calibrated against a reference electricity meter (20 s resolution),
# 29 compressor runs of a reference UltraSource T comfort (13), constant
# ~16.5 °C borehole. Values are TOTAL heat-pump draw INCLUDING the brine and
# heating-circuit pumps; the compressor term is derived by subtracting the
# configured pump wattages so Total Electrical Power reproduces the measurement
# whatever the pump options are set to.
#
# Why not thermal / COP any more: DpId 29051 and 20052 are only polled every
# ~15 min on this bus (passive observation), so runs were picked up late and
# held after they ended; per-run error 0.4×–1.6×. DpId 20053 (operating
# message) is polled every ~75 s and matches the real start/stop within ~1 min.
#
# Physics: P_el = Q_th(mod) / COP,  COP = η · T_cond / (T_cond − T_brine + Δ)
#   Q_th(mod)  heat output, linear in compressor modulation. Anchored on the
#              measured 7.1 kW at 30 % (16.5 °C brine) and the datasheet's
#              modulation span 4.7–13.3 kW (×2.83) scaled by the same brine
#              factor (7.1/4.7) → ~20 kW at 100 % (+0.186 kW per %). Fresh
#              29051 polls agree (43 % → 9.1 kW, 55 % → 11.7 kW).
#   COP        constant fraction of Carnot over the lift from brine to the
#              heat-generator temperature (DpId 7, ~75 s), plus a lumped
#              heat-exchanger approach Δ. η and Δ fitted on 42 fresh-poll
#              meter points (space heating rmse 0.12 kW, DHW 0.64 kW) — they
#              are only jointly meaningful (effective COP), not individually.
#   Values are the TOTAL heat-pump draw incl. brine + heating pumps.
# Backtest on 22 quiet runs (minute level): space heating −7 % (±0.10 kWh/run),
# DHW+heater −3 % (±0.15 kWh/charge); old thermal/COP model −19 % / −8 %.
# NOT identifiable from the Sep/Oct data: whether COP drops further at high
# load (larger HX approach) and whether the brine sags during long high-load
# runs (borehole extraction per metre rises sharply at full power). Both would make the
# real draw on cold days HIGHER than modelled → model_in_range flag above
# SH_VALIDATED_MAX_MODULATION. v0.5.2: the first effect is now fitted from
# autumn field data up to 73 % (MODEL_LOAD_K below); brine sag is still open.
# Raise by one with EVERY change of model_elec_kw or brine_correction_k (v0.5.8):
# the calibration then recalculates its records instead of reading the change as wear.
MODEL_FORMULA: int         = 1
MODEL_Q_AT_MIN_KW: float   = 7.1     # kW_th at 30 % modulation, 16.5 °C brine
MODEL_Q_PER_PCT_KW: float  = 0.186   # kW_th per % modulation
MODEL_MIN_MODULATION: float = 30.0   # % — lowest value ever observed running
# v0.5.5: 0.795 / 1.03. Winter check against the reference meter (~190 metered
# runs, Sep–Dec, pumps counted once): v0.5.4 read 1–4 % low in every period and
# at every modulation, so one common factor; a free refit of η/Δ/k_load was not
# better on held-out periods.
MODEL_ETA: float           = 0.772   # effective Carnot fraction (fitted)
MODEL_APPROACH_K: float    = 22.3    # K, lumped approach (fitted, with η)
# v0.5.2: load-dependent lift. The heat exchangers need a larger temperature
# difference at higher heat flow, so COP falls faster with load than the
# constant approach assumed (metered COP ~5.8 at 30 % → ~4.6 at 60–80 %).
# Extra lift per kW of heat output above the minimum-modulation output.
# Fitted on 220 fresh-poll meter points, Sep–Nov, modulation 30–73 %:
# bias at > 50 % modulation −0.18 kW → +0.01 kW, ≤ 40 % unchanged.
# Provisional — to be re-checked with cold-weather and brine-sensor data.
MODEL_LOAD_K: float        = 0.70    # K per kW_th above MODEL_Q_AT_MIN_KW
SH_VALIDATED_MAX_MODULATION: float = 75.0   # v0.5.2: data now covers up to 73 %
# DHW: the controller holds ~70 % until T_gen ≈ 50 °C, then winds modulation
# down to ~33 % by 55.5 °C (seen in all charges, incl. one charge with 1-min polls).
# Modulation itself is only polled every ~15 min, so during a charge it is
# derived from T_gen (polled every ~75 s) via this controller curve.
DHW_MODULATION_CURVE: tuple[tuple[float, float], ...] = ((50.0, 70.0), (55.5, 33.0))

# Electric heater (Heizstab) — v0.5.0 rule. Only the weekly legionella/boost
# charge (setpoint 62 °C, above what the heat pump can reach) uses it: the
# controller charges with the compressor up to ~52 °C, stops it, and the heater
# finishes the charge (measured 4.22–4.28 kW, 61 min, on two metered boosts). Normal
# 47 °C charges keep status 8 for 3–15 min after the compressor stops with NO
# heater — the old rule (compressor off + below setpoint) could misfire there.
HEATER_BOOST_MIN_SETPOINT: float = 55.0   # °C — DHW setpoint beyond HP reach
# v0.5.1: which job the compressor is doing. Charging the tank needs a hot
# heat generator (≥ ~46 °C within 1–2 min of the switch, 52–59 °C during the
# charge); space heating never exceeded 37.5 °C (outdoor down to 6 °C). The
# DHW status (2052) lags the real switch by up to ~10 min, and during a boost
# the compressor restarts for SPACE HEATING while the heater finishes the tank
# with status still 8 — so status alone cannot tell the two jobs apart.
DHW_REGIME_MIN_TGEN: float = 44.0          # °C — compressor on & T_gen ≥ this ⇒ DHW
# v0.5.2: stuck operating message. A fresh modulation frame > 0 proves the
# compressor runs although 20053 says 0 — but only if it arrives this long
# after 20053 switched to 0: the controller still reports the old modulation
# ~30 s after a normal stop.
OPMSG_OVERRIDE_GUARD_S: float = 180.0
# v0.5.3: datapoint freshness. The gateway decides which datapoints it polls,
# and a setpoint change in the vendor app changed that set in the field: 20053
# kept its last value (0) for hours while the compressor ran (start counter,
# modulation and meter all showed the run). The integration therefore tracks
# when each datapoint was last RECEIVED (every frame, changed or not) and only
# trusts values that are fresh. 20053 is normally polled every ~75 s,
# modulation (20052) every ~15 min (more often while the app is in use).
OPMSG_FRESH_S: float = 300.0        # s — 20053 older than this is not trusted
MODULATION_FRESH_S: float = 1200.0  # s — fallback on/off from 20052 within this
OPMSG_STALE_WARN_S: float = 600.0   # s — log a warning once per stale episode
# v0.5.4: DpId 30 ("Heat Pump Power", group 60/254) is the live compressor
# modulation: within ±2 % of every 20052 poll (98 % of 389), its 0↔>0 edges
# coincide with the metered start/stop steps, polled every few seconds in the
# field. Primary on/off AND modulation source while fresh; the v0.5.3 chain
# (20053 → 20052) is the fallback.
HP_POWER_FRESH_S: float = 300.0     # s — DpId 30 older than this is not trusted
HEATER_LATCH_FALLBACK_DHW: float = 50.0   # °C — restart mid-charge: tank this
                                          # warm ⇒ compressor phase already done


# ── Measured brine temperature (v0.5.5, optional) ───────────────────────────
# The model anchor (16.5 °C) is NOT the real brine temperature: η and Δ were
# fitted together with it, and it reproduces the meter while the real running
# brine inlet is ~11.5 °C. The measured value therefore only SHIFTS the anchor
# by (brine − BRINE_REF_C). One-sided on purpose: brine warmer than the
# reference (autumn, ~13 °C and more) needed no correction against the meter,
# so only colder brine — the direction not covered by data yet — acts.
BRINE_REF_C: float            = 11.5    # °C, running inlet at calibration
BRINE_MAX_CORRECTION_K: float = 8.0     # K, cap on the shift
BRINE_MIN_VALID_C: float      = -10.0   # °C, plausibility window
BRINE_MAX_VALID_C: float      = 30.0    # °C
# At rest the probe drifts toward room temperature; ~10 min after a start it
# has settled (field data). Before that, and on a sensor failure, the last
# settled value is held for up to BRINE_HOLD_S, then no correction.
BRINE_SETTLE_S: float         = 600.0   # s of compressor running
BRINE_STALE_S: float          = 3600.0  # s without any report → sensor frozen
BRINE_HOLD_S: float           = 86400.0 # s a settled value stays usable

# ── Heat output for the COP (v0.5.5) ────────────────────────────────────────
# Linear fit of the unit's own reported heat output (DpId 29051, heat-pump
# source) on ~1,200 polls Sep–Dec, 30–83 % modulation, T_gen 28–60 °C; median
# deviation 1.6 %. Used instead of the raw value because 29051 is polled only
# every ~15 min and keeps its last value after a stop. Independent of
# MODEL_Q_* above, which only shapes the electrical fit.
HEAT_AT_MIN_KW: float    = 6.27      # kW_th at 30 % and T_gen 35 °C
HEAT_PER_PCT_KW: float   = 0.166     # kW_th per % modulation
HEAT_PER_K_KW: float     = -0.053    # kW_th per K of T_gen
HEAT_REF_TGEN_C: float   = 35.0
HEAT_TGEN_RANGE_C: tuple[float, float] = (25.0, 60.0)   # fitted range, clamped


def brine_correction_k(brine_c: float) -> float:
    """Shift of the model source temperature for a settled brine inlet (K, ≤ 0)."""
    return max(-BRINE_MAX_CORRECTION_K, min(0.0, float(brine_c) - BRINE_REF_C))


def model_heat_kw(modulation: float, t_gen: float) -> float:
    """Heat output (kW_th) for the COP. Caller guarantees a running compressor."""
    m = max(MODEL_MIN_MODULATION, float(modulation))
    t = max(HEAT_TGEN_RANGE_C[0], min(HEAT_TGEN_RANGE_C[1], float(t_gen)))
    return (HEAT_AT_MIN_KW + HEAT_PER_PCT_KW * (m - MODEL_MIN_MODULATION)
            + HEAT_PER_K_KW * (t - HEAT_REF_TGEN_C))


def model_elec_kw(modulation: float, t_gen: float, t_brine: float) -> float:
    """Total heat-pump electrical draw (kW, incl. pumps) from the v0.5.0
    physics model. Caller guarantees the compressor is running."""
    m = max(MODEL_MIN_MODULATION, float(modulation))
    q = MODEL_Q_AT_MIN_KW + MODEL_Q_PER_PCT_KW * (m - MODEL_MIN_MODULATION)
    lift = (max(0.0, float(t_gen) - float(t_brine)) + MODEL_APPROACH_K
            + MODEL_LOAD_K * (q - MODEL_Q_AT_MIN_KW))          # v0.5.2
    return q * lift / (MODEL_ETA * (float(t_gen) + 273.15))


def interp_curve(x: float, curve) -> float:
    """Piecewise-linear interpolation, clamped to the end values."""
    if x <= curve[0][0]:
        return curve[0][1]
    for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return curve[-1][1]


# ── Health index (v0.3.2) ──────────────────────────────────────────────────
# Self-referential heat-pump health model. Two MEASURED daily features fused
# with Hotelling's T² against the unit's own rolling baseline:
#
#   CycleRate(day) = Δ DpId 2080 (WEZ Switch Cycles, hardware counter)
#   η(day)         = PF(day) / mean COP_carnot(day)          ("Gütegrad")
#     PF(day)      = ∫ DpId 29051 (thermal kW) dt  /  Δ DpId 23009 (kWh)
#     COP_carnot   = T_flow[K] / (T_flow − T_source)   per SH sample
#
# Design invariants (see AUDIT_v0.3.2 §"Model provenance"):
#   • ONLY measured CAN datapoints enter the model — the synthetic
#     the displayed model COP is deliberately NOT an input (it contains no
#     measured electrical quantity, so η built on it would be circular).
#   • Mode gate uses real status datapoints: DHW via DpId 2052 == 8,
#     passive cooling via DpId 2051 == 9 (NOT the derived cooling-energy
#     estimate, which is a configured plug value).
#   • No fixed absolute thresholds — "elevated" is the baseline's own
#     empirical 95th percentile; "high" is the parametric Hotelling-T²
#     control limit (closed-form F quantile for p = 2). Hoval publishes no
#     field-level health thresholds for this unit; absolute numbers would
#     be fabricated.
#   • Δ DpId 23009 is quantised to 1 kWh — days below HEALTH_MIN_ELEC_KWH
#     are rejected rather than divided into noise.
HEALTH_SAMPLE_INTERVAL_S   = 300    # s between telemetry samples (5 min)
HEALTH_MAX_GAP_S           = 900    # s — longer sample gaps are not integrated
                                    # (restart / outage must not create energy)
HEALTH_MIN_COVERAGE_S      = 12 * 3600  # observed seconds for a day to count
HEALTH_MIN_SH_S            = 2 * 3600   # min SPACE_HEATING_ACTIVE time per day
HEALTH_PURITY_MAX          = 0.05   # (DHW+cooling)/observed — spec §4 "purity"
HEALTH_MIN_ELEC_KWH        = 5.0    # min daily Δ23009 vs 1 kWh quantisation
HEALTH_MIN_CARNOT_SAMPLES  = 6      # min valid SH samples for a daily Carnot mean
HEALTH_TSINK_XCHECK_MAX_C  = 3.0    # |flow − heat_gen| beyond this → suspect
HEALTH_MAX_SUSPECT_FRAC    = 0.5    # reject day if most SH samples suspect
HEALTH_ETA_PLAUSIBLE       = (0.08, 0.85)  # Gütegrad plausibility band.
# NOTE the floor is far below the literature's 0.4-0.6 "Gütegrad" range on
# purpose: literature values reference the refrigerant-side lift, while this
# η divides a WHOLE-UNIT daily PF (pumps + standby in Δ23009) by the pure
# WATER-side Carnot COP — which at this installation's small floor-heating
# lift (~13.5 K → COP_carnot ≈ 22) yields healthy values near 0.18. A 25 %
# efficiency loss must land INSIDE the band (≈ 0.13) so degradation is
# flagged by the T² model, not rejected as bad data; only pipeline-grade
# implausibility (η < 0.08, e.g. PF < 2 at this lift) is excluded.
# Calibrated by the end-to-end simulation in tests/test_health.py.
HEALTH_BASELINE_WINDOW     = 90     # qualifying days in the rolling baseline
HEALTH_BASELINE_MIN        = 30     # min qualifying days before an index exists
HEALTH_SIGMA_FLOOR         = 1e-6   # σ floor — degenerate baselines never div/0
HEALTH_RIDGE_EPS           = 0.01   # Σ + εI when near-singular (spec §8)
HEALTH_ELEVATED_PCTL       = 0.95   # empirical percentile → "elevated"
HEALTH_HIGH_F_Q            = 0.99   # F quantile → parametric "high" limit
HEALTH_ALERT_RUN_DAYS      = 5      # consecutive elevated days → sustained alert
HEALTH_STALE_MODE_DAYS     = 14     # no qualifying day in this many days
                                    # → insufficient_mode_data (e.g. summer)
HEALTH_HISTORY_MAX_DAYS    = 400    # stored day records (enables YoY anchor)
HEALTH_YOY_TOLERANCE_DAYS  = 21     # centre-match slack for the YoY window
HEALTH_STORE_SUFFIX        = "health"   # Store key suffix

# ── Cold-start / stale-restore readiness (v0.3.3) ──────────────────────────
# After a restart the coordinator seeds self._data from its Store for every
# PERSISTENT_DPIDS entry, and get_value() returns those seeded values
# indistinguishably from live ones. Integrating them is *worse* than having
# no data: a stale modulation/thermal pair fabricates heat that was never
# produced (or misses heat that was), while Δ23009 and Δ2080 are device-side
# counters that advance regardless of whether HA was listening. The result
# is a corrupted η paired with a CORRECT cycle rate — precisely the
# decoupled signature the T² fusion is designed to read as a fault.
#
# The coordinator already distinguishes the two cases: _restored_dpids holds
# every dp_id still seeded from the Store and drops it the moment a live
# frame arrives (coordinator.is_restored()). The health sampler uses that.
#
# Two tiers, because CAN broadcasts only on change and a pure freshness gate
# would deadlock on a datapoint that legitimately never changes:
#   FRESH_REQUIRED  — no timeout, ever. These drive mode classification and
#     the thermal integral, so a stale value is actively corrupting. They
#     also self-heal within minutes *whenever the machine actually runs*,
#     which is exactly when they matter; if the machine never runs, samples
#     stay blind and the day correctly fails to qualify anyway.
#   SETTLE_REQUIRED — freshness OR a bounded settle window. These are gates,
#     not integrands: once the window has passed, an un-rebroadcast value is
#     far more likely genuinely unchanged than stale, and a wrong gate is
#     lossy (day rejected) rather than corrupting.
# Counter endpoints are handled separately and ALWAYS require freshness —
# see _DayAccumulator; a stale endpoint corrupts Δ directly, and a counter
# that never goes fresh correctly rejects the day via elec_delta_too_small.
HEALTH_FRESH_REQUIRED      = (DP_MODULATION, DP_THERMAL_POWER)
HEALTH_SETTLE_REQUIRED     = (DP_STATUS_WW, DP_STATUS_HC, DP_HEAT_GEN)
HEALTH_SETTLE_S            = 3600   # s — bounded settle window for the above

# Mid-day unobserved time (stale-restore blindness OR a sample gap longer
# than HEALTH_MAX_GAP_S) beyond which the day is rejected.
#
# This is NOT merely a data-quantity rule. Blind time creates a structural
# numerator/denominator mismatch that no amount of skipping can repair: the
# thermal integral covers only observed seconds, while Δ23009 is endpoint-
# based and therefore includes every kWh the machine drew while HA was
# blind. PF is understated by exactly that energy, so the day must be
# rejected rather than baselined.
# Derivation of the bound: qualifying days carry ≥ HEALTH_MIN_ELEC_KWH
# (5 kWh); holding the induced PF error under ~5 % means the unobserved
# window must cover < 0.25 kWh, which at a typical ~1.5 kW compressor draw
# is ~10 minutes.
# Blindness at the START of a day is not counted — the day's counter
# endpoints and its thermal integral then both begin at the first observed
# sample, so they stay mutually consistent and no mismatch exists.
HEALTH_MAX_UNKNOWN_S       = 600
# Heating-program strings that exclude SPACE_HEATING_ACTIVE (spec §3 —
# "Summer"/idle programs). Matched case-insensitively as substrings; an
# unseen program datapoint never blocks classification.
HEALTH_EXCLUDED_PROGRAMS   = ("sommer", "summer", "standby", "aus")

# Confidence-sensor component weights (data certainty, NOT health level).
# confidence = 100 × maturity × Σ(wᵢ · componentᵢ); see health.py.
HEALTH_CONF_W_RESOLUTION   = 0.30   # daily elec delta vs 1 kWh quantisation
HEALTH_CONF_W_YIELD        = 0.30   # qualifying-day yield over recent days
HEALTH_CONF_W_SENSOR       = 0.20   # 1 − sensor-suspect fraction
HEALTH_CONF_W_CONDITION    = 0.20   # Σ conditioning (|ρ| near 1 → T² unstable)
HEALTH_CONF_ELEC_FULL_KWH  = 20.0   # Δ23009 ≥ this → full resolution score
HEALTH_CONF_YIELD_WINDOW   = 14     # days over which yield is measured


# ── Dispatcher signal builders ─────────────────────────────────────────────
def dp_signal(entry_id: str, dp_id: int) -> str:
    return f"{DOMAIN}_{entry_id}_dp_{dp_id}"

def heater_signal(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_electric_heater"

def cooling_signal(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_passive_cooling"

def connection_signal(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_connection"

def health_signal(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_health"


def monthly_signal(entry_id: str) -> str:
    """Dispatcher signal: monthly figures changed (v0.5.6)."""
    return f"{DOMAIN}_{entry_id}_monthly"


def calibration_signal(entry_id: str) -> str:
    """Dispatcher signal: calibration results changed (v0.5.7)."""
    return f"{DOMAIN}_{entry_id}_calibration"


# ── Sensor descriptions ───────────────────────────────────────────────────
@dataclass(frozen=True)
class HovalSensorDescription:
    dp_id: int
    key: str
    name: str
    typename: str
    decimal: int
    unit: str
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    icon: str | None = None
    entity_category: EntityCategory | None = None
    enabled_default: bool = True
    # v0.5.0: (function group, function number) this value must come from.
    # None = accept any source (pre-v0.5.0 behaviour). Set only where the
    # same DpId is broadcast by several units and the values differ.
    source: tuple[int, int] | None = None


SDC = SensorDeviceClass
SC  = SensorStateClass
EC  = EntityCategory

SENSOR_DESCRIPTIONS: tuple[HovalSensorDescription, ...] = (
    # ── Temperatures ──────────────────────────────────────────────────────
    HovalSensorDescription(0,   "outdoor_temp",
        "Outdoor Temperature",             "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        source=(0, 0)),   # v0.5.0: HC1 (1/0) and room unit (6/1) reuse DpId 0
    HovalSensorDescription(1,   "room_temp",
        "Room Temperature",                "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(2,   "flow_temp",
        "Flow Temperature",                "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(4,   "dhw_temp",
        "DHW Temperature",                 "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(7,   "heat_gen_temp",
        "Heat Generator Temperature",      "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(16,  "solar_storage_temp",
        "Solar Storage Temperature",       "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        enabled_default=False),
    HovalSensorDescription(118, "circulation_temp",
        "Circulation Temperature",         "U16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        enabled_default=False),

    # ── Thermal power & performance ───────────────────────────────────────
    HovalSensorDescription(30,  "heat_pump_power",
        "Heat Pump Power",                 "U8",  0, "%",  None, SC.MEASUREMENT,
        "mdi:heat-pump", source=(60, 254)),   # v0.5.3: only sent from 60/254
    HovalSensorDescription(8,   "power_limit",
        "Power Limit",                     "S16", 1, "%",  None, SC.MEASUREMENT,
        "mdi:gauge"),
    HovalSensorDescription(20052, "compressor_modulation",
        "Compressor Modulation",           "U8",  0, "%",  None, SC.MEASUREMENT,
        "mdi:sine-wave"),
    HovalSensorDescription(29051, "current_heating_power",
        "Current Heating Power",           "U32", 1, "kW", SDC.POWER, SC.MEASUREMENT,
        source=(10, 1)),  # v0.5.0: HC1 (1/0) and DHW (2/0) send their own 29051
    HovalSensorDescription(23009, "total_wez_electrical_energy",
        "Total WEZ Electrical Energy",     "U32", 3, "MWh", SDC.ENERGY,
        SC.TOTAL_INCREASING),
    HovalSensorDescription(2080, "wez_switch_cycles",
        "WEZ Switch Cycles",               "U32", 0, "",   None, SC.TOTAL_INCREASING,
        "mdi:counter"),

    # ── Status ────────────────────────────────────────────────────────────
    HovalSensorDescription(2051, "status_heating_circuit",
        "Heating Circuit Status",          "U8",  0, "",   None, None, "mdi:radiator"),
    HovalSensorDescription(2052, "status_dhw",
        "DHW Status",                      "U8",  0, "",   None, None, "mdi:water-boiler"),
    HovalSensorDescription(2053, "status_heat_pump",
        "Heat Pump Status",                "U8",  0, "",   None, None, "mdi:heat-pump"),
    HovalSensorDescription(34,   "operating_status",
        "Operating Status",                "U8",  0, "",   None, None, "mdi:information",
        source=(60, 254)),                    # v0.5.3: only sent from 60/254
    HovalSensorDescription(20051, "wez_fa_status",
        "WEZ FA Status",                   "U8",  0, "",   None, None,
        "mdi:heat-pump-outline", EC.DIAGNOSTIC, enabled_default=False),
    HovalSensorDescription(20053, "wez_operating_message",
        "WEZ Operating Message",           "U8",  0, "",   None, None, "mdi:message"),
    HovalSensorDescription(20125, "wez_operational_flag",
        "WEZ Operational Flag",            "U8",  0, "",   None, None,
        "mdi:flag", EC.DIAGNOSTIC, enabled_default=False),
    HovalSensorDescription(23085, "emissions_test_active",
        "Emissions Test Active",           "U8",  0, "",   None, None,
        "mdi:test-tube", EC.DIAGNOSTIC, enabled_default=False),
    HovalSensorDescription(38012, "smart_grid_status",
        "Smart Grid Status",               "U8",  0, "",   None, None,
        "mdi:transmission-tower"),

    # ── Setpoints ─────────────────────────────────────────────────────────
    HovalSensorDescription(1001, "room_setpoint",
        "Room Setpoint",                   "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(1002, "flow_setpoint",
        "Flow Setpoint",                   "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(1004, "dhw_setpoint",
        "DHW Setpoint",                    "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(1007, "heat_gen_setpoint",
        "Heat Generator Setpoint",         "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(3051, "normal_room_temp",
        "Normal Room Temperature",         "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(3053, "economy_room_temp",
        "Economy Room Temperature",        "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(3054, "normal_room_temp_hc2",
        "Normal Room Temperature HC2",     "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        enabled_default=False),
    HovalSensorDescription(5051, "normal_dhw_setpoint",
        "Normal DHW Setpoint",             "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(5086, "economy_dhw_setpoint",
        "Economy DHW Setpoint",            "U8",  0, "°C", SDC.TEMPERATURE, SC.MEASUREMENT),
    HovalSensorDescription(7036, "const_heating_flow",
        "Constant Heating Flow Setpoint",  "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        enabled_default=False),
    HovalSensorDescription(7047, "const_cooling_flow",
        "Constant Cooling Flow Setpoint",  "S16", 1, "°C", SDC.TEMPERATURE, SC.MEASUREMENT,
        enabled_default=False),

    # ── Operating modes ───────────────────────────────────────────────────
    HovalSensorDescription(3032, "control_strategy",
        "Control Strategy",                "U8",  0, "",   None, None, "mdi:strategy"),
    HovalSensorDescription(3050, "heating_mode",
        "Heating Operating Mode",          "U8",  0, "",   None, None,
        "mdi:home-thermometer"),
    HovalSensorDescription(9075, "heat_pump_mode",
        "Heat Pump Operating Mode",        "U8",  0, "",   None, None, "mdi:heat-pump"),

    # ── Firmware extensions (not in official April 2026 Excel) ─────────────
    HovalSensorDescription(502,  "active_heating_program",
        "Active Heating Program",          "STR", 0, "",   None, None,
        "mdi:calendar-text"),
    HovalSensorDescription(4005, "circuit_name",
        "Heating Circuit Name",            "STR", 0, "",   None, None, "mdi:label",
        source=(1, 0)),   # v0.5.0: DHW/WEZ/general also send 4005
)

SENSOR_BY_DPID: dict[int, HovalSensorDescription] = {
    s.dp_id: s for s in SENSOR_DESCRIPTIONS
}

# DpIds whose last-known value survives a Home Assistant restart.
#
# 23009 is the hardware lifetime-energy counter (entity-level restore only,
# pre-existing). The rest feed the derived power/COP calculations
# (HovalCANCoordinator.cop / electric_heater_on / passive_cooling_on /
# heat_pump_active); persisting them closes the gap where CAN only
# broadcasts a datapoint on change, so a value that hasn't changed since
# before the restart might otherwise not arrive again for a long time,
# leaving Total Electrical Power sitting at Unknown. Used both for each raw
# sensor's own entity-level restore (HovalPersistentSensor) and, in the
# coordinator, to seed internal state from HA's Store before any CAN data
# has arrived — see HovalCANCoordinator._async_load_persisted().
PERSISTENT_DPIDS: frozenset[int] = frozenset({
    DP_WEZ_ELEC_TOTAL,
    DP_WEZ_CYCLES,      # v0.3.2 — health sampler needs cycles right after restart
    DP_STATUS_HP, DP_STATUS_HC, DP_STATUS_WW,
    DP_MODULATION, DP_HEAT_GEN, DP_THERMAL_POWER,
    DP_DHW_ACTUAL, DP_DHW_SETPOINT,
    DP_OPMSG,           # v0.5.0 — compressor on/off source for the power model
})

# v0.5.0: every DpId that feeds the electrical model / heater rule. Power and
# energy sensors re-sample on any of them (plus heater/cooling signals).
MODEL_INPUT_DPIDS: tuple[int, ...] = (
    DP_OPMSG, DP_STATUS_WW, DP_HEAT_GEN, DP_MODULATION, DP_DHW_ACTUAL,
    DP_DHW_SETPOINT, DP_HP_POWER,
)

# ── Coordinator-level persistent storage (HA Store helper) ─────────────────
STORAGE_VERSION = 1
# Debounce window for writing PERSISTENT_DPIDS to disk: CAN can broadcast a
# changing datapoint every ~2 s, so every update would otherwise hit flash
# storage constantly. Store.async_delay_save coalesces repeated calls within
# this window into a single write, and still flushes on HA shutdown.
PERSIST_SAVE_DELAY_S = 30

# ── Monthly figures (v0.5.6, monthly.py) ───────────────────────────────────
MONTHLY_STORE_SUFFIX: str         = "monthly"
MONTHLY_SAMPLE_INTERVAL_S: int    = 60
MONTHLY_MAX_GAP_S: float          = 180.0     # cap for one interval
MONTHLY_SAVE_DELAY_S: int         = 300
MONTHLY_PUBLISH_INTERVAL_S: float = 86400.0   # attribute refresh
MONTHLY_HISTORY_MAX: int          = 240       # months kept
MONTHLY_LOW_MODULATION: float     = 35.0      # % limit for the brine difference
# Minimum data for a figure to count; below → Unknown and no statistics row.
MONTHLY_MIN_COVERAGE_S: float     = 20 * 86400.0
MONTHLY_MIN_BRINE_S: float        = 5 * 3600.0
MONTHLY_MIN_ELEC_KWH: float       = 5.0

# ── Calibration against the house meter (v0.5.7, calibration.py) ───────────
CONF_HOUSE_ENTITY = "house_power_entity"        # total house load incl. heat pump
CONF_SOLAR_ENTITY = "solar_power_entity"        # panel power, only to skip strong sun
CONF_AUTO_CORRECTION = "auto_correction"        # off = watch mode
CONF_MINUTE_LOG = "minute_log"
CAL_STORE_SUFFIX: str          = "calibration"
CAL_LOG_DIR: str               = "hoval_can_log"  # in the HA config folder, never in www
CAL_LOG_FLUSH_S: int           = 600
CAL_LOG_KEEP_DAYS: int         = 400       # about 13 months
CAL_LOG_KEEP_DAYS_OFF: int     = 3         # only what the nightly job needs
CAL_BUFFER_MIN: int            = 3 * 1440  # minutes held for the nightly job
CAL_NIGHT_HOUR: int            = 23        # local time
CAL_HOUSE_STALE_S: float       = 600.0     # meter silent → value not used
CAL_HOUSE_MAX_KW: float        = 60.0      # plausibility window, below 0 is impossible
# Jump detection and weighting: values of the study of 23 Sep – 26 Dec 2026.
CAL_EDGE_MIN_KW: float         = 0.6       # smallest usable start/stop
CAL_SPEED_MIN_KW: float        = 0.25      # smallest usable speed change
CAL_SPEED_QUIET_KW: float      = 0.12      # model must be steady before and after
# Starts and stops measured in strong sun read 3–5 % lower than in the dark.
CAL_MAX_SOLAR_KW: float        = 2.0
CAL_NOISE_FLOOR_KW: float      = 0.03      # σ = floor + share · min(noise, cap)
CAL_NOISE_SHARE: float         = 0.5
CAL_NOISE_CAP_KW: float        = 0.6
CAL_CLEAN_SHARE: float         = 0.75      # expected share of undisturbed jumps
CAL_OUTLIER_KW: float          = 0.8       # width of disturbed jumps
CAL_HIGH_SPEED_PCT: float      = 70.0      # "high speed" deviation refers to this
CAL_PRIOR: tuple               = (0.05, 0.10, 0.05)  # heating, speed part, hot water
CAL_BRINE_PRIOR: float         = 0.02      # per K
CAL_BRINE_SLOPE_RANGE_K: float = 3.0
CAL_WINDOW_DAYS                = {"heating": 60, "high_speed": 60, "hot_water": 180}
CAL_JUMP_KEEP_DAYS: int        = 400
CAL_MIN_JUMPS                  = {"heating": 60, "high_speed": 20, "hot_water": 20}
CAL_MIN_DAYS: int              = 10        # different days with such jumps
CAL_UNCERTAINTY_MAX            = {"heating": 0.01, "high_speed": 0.01, "hot_water": 0.015}
CAL_LIMIT                      = {"heating": 0.05, "high_speed": 0.08, "hot_water": 0.05}
CAL_MAX_STEP: float            = 0.01      # per month
CAL_FOLDS: int                 = 5
# Wear: monthly drift against the reference model.
WEAR_MIN_MONTHS: int           = 15
WEAR_MIN_COVERAGE_DAYS: float  = 20.0
WEAR_CONDITION_NOISE: float    = 0.007     # month-to-month scatter not explained
WEAR_INFLATION: float          = 2.2       # neighbouring months are not independent
WEAR_SIGMAS: float             = 2.6
WEAR_MIN_DRIFT: float          = 0.02      # "watch"
WEAR_CHECK: float              = 0.05      # "check"
WEAR_SUDDEN: float             = 0.05
WEAR_SUDDEN_SIGMAS: float      = 3.5
WEAR_SUDDEN_MIN_MONTHS: int    = 3
WEAR_STATUS_OPTIONS            = ("learning", "normal", "watch", "check")

# ── v0.5.8 ─────────────────────────────────────────────────────────────────
# Values without an entity: (function group, function number, DpId). They are
# only logged and shown in the diagnostics until their meaning is confirmed.
RAW_HEAT_TOTAL                 = (10, 1, 29050)   # very probably lifetime heat, kWh
RAW_HOURS                      = (10, 1, 2081)    # operating hours
RAW_PUMP_SPEED                 = (60, 254, 22)    # probably main pump speed, unit open
RAW_GROUPS                     = (1, 2, 10, 60)   # heating, hot water, heat generator
RAW_MAX_KEYS: int              = 300
CAL_DONE_MARGIN: int           = 30       # last minutes wait for the next night
CAL_NEAR_MIN: int              = 16       # another change this close → jump marked
WEAR_EVENTS_MAX: int           = 50
# Brine monitor (brine_monitor.py): a message, not a protection. Provisional
# limits, chosen by the author, not by Hoval.
BRINE_WATCH_C: float           = 5.0
BRINE_WATCH_S: float           = 300.0
BRINE_CHECK_C: float           = 4.0
BRINE_CHECK_S: float           = 180.0
BRINE_CLEAR_C: float           = 6.0
BRINE_CLEAR_S: float           = 600.0
BRINE_MONITOR_GAP_S: float     = 180.0    # longer pause between readings → restart timers
BRINE_MONITOR_INTERVAL_S: int  = 30
BRINE_MONITOR_OPTIONS          = ("normal", "watch", "check")
BRINE_MONITOR_STORE: str       = "brine_monitor"
BRINE_EPISODES_MAX: int        = 20


def brine_monitor_signal(entry_id: str) -> str:
    """Dispatcher signal: brine monitor evaluated (v0.5.8)."""
    return f"{DOMAIN}_{entry_id}_brine_monitor"
