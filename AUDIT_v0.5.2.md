# Hoval CAN 0.5.2 — Field Audit: Stuck Operating Message, Load-Dependent COP

**Baseline:** Home Assistant Core 2026.9 (unchanged requirements)
**Predecessor:** 0.5.1
**Evidence:** reference installation, start of the heating season — 1-min
house-load series from a reference electricity meter, Hoval CAN history (six
exports, ~6 weeks), and a minute-by-minute replay of that history through the
real coordinator code (v0.5.1 vs v0.5.2), with gateway disconnects/restarts
emulated. Installation-specific data is kept out of the repository.

---

## Executive summary

Two field findings, both fixed:

1. **The operating message (DpId 20053) can stay at 0 while the compressor
   runs.** Seen once in the data: 96 min with the compressor clearly running
   (fresh modulation frames 39–50 %, metered +1.5 kW) while 20053 kept
   reporting 0. v0.5.1 showed 0 kW for the whole period. Most likely trigger:
   the Hoval app and the unit display were in use at the same time (the gateway
   poll pattern changes then). v0.5.2 lets fresh modulation frames override a
   stuck 0, behind a 3-minute guard after every live stop.
2. **Space heating read ~10–20 % low above 60 % modulation.** The model's lift
   ignored that the condenser/evaporator temperature differences grow with heat
   output. v0.5.2 adds a load term (0.70 K per kW of heat above the
   minimum-modulation output); unchanged at minimum modulation.

Replay results (same data, both versions, against the meter):

| Unit | n | v0.5.1 | v0.5.2 |
|---|---|---|---|
| Stuck-message interval (96 min, metered 2.61 kWh) | 1 | 0.00 kWh | **2.55 kWh** |
| False overrides elsewhere (all data) | — | — | **none** |
| Space heating, max mod ≤ 40 % | 100 | −4 % | −3 % |
| Space heating, max mod 40–50 % | 27 | −4 % | −3 % |
| Space heating, max mod 50–60 % | 11 | −16 % | −12 % |
| Space heating, max mod > 60 % | 3 | −10 % | **−1 %** |
| Normal DHW charges (sum) | 4 | −9.5 % | **−3.8 %** |
| Boost charges incl. heater (sum) | 3 | −4.4 % | −3.3 % |

Per-run medians (robust to household spikes, but the 50–60 % bucket still mixes
in baseline noise); on fresh-poll points the bias above 50 % is +0.01 kW. Total heat-pump energy over the whole data set: +5.1 %
(353 → 371 kWh), of which 2.6 kWh is the recovered stuck interval.

---

## F-01 — Stuck operating message drops a whole run (High)

**Observed:** normal stop (20053 → 0, modulation → 0), then a restart about
40 min later. Modulation frames 39 → 50 % arrive every few minutes, the meter
shows the run, but 20053 stays 0 for 96 min. v0.5.1 trusts 20053 first, so
`heat_pump_active` was False throughout. This is the only occurrence in six
weeks of data.

**Why not use the heat output (29051)?** It holds its last nonzero value for a
long time after a stop (stale 6–7 kW values seen after stops), so it is
not evidence of running.

**Why a guard?** The modulation frame that arrives ~30 s after a normal stop
can still carry the old value (seen: 30 % 32 s after a stop). A modulation
frame only counts if it arrives ≥ `OPMSG_OVERRIDE_GUARD_S` (180 s) after the
last live 0 → 1 → 0 switch. A frame at/below 1 % ends the override at once.

**Fix (`coordinator.py`):**
- `_track_compressor_evidence()` (runs before the value is stored) records the
  time of the last live 20053 switch to 0 and of the latest modulation frame
  > threshold. Repeated 0 frames do not move the reference.
- `heat_pump_active`: 20053 == 1 → on; 20053 == 0 → on only if
  `_modulation_overrides_opmsg`; no 20053 ever → modulation fallback (unchanged).
- New diagnostic `opmsg_overridden` (diagnostics "derived" and an attribute of
  the heat-pump electrical power sensor) shows when the override is active.

## F-02 — Override after restart / reconnect (found during the replay, fixed before release)

The first replay showed a 5-min false override around a Home Assistant
restart: modulation repeated a cached 30 % right after the restart while the
compressor was off (meter flat). Two code paths could cause this in the field:
20053 restored from storage counts as "0 with no reference", and a reconnect
kept the old stop time. **Fix:** the override needs a *live* 20053 0-frame on
the current connection (restored values never set the reference); all
override timing is cleared on disconnect (`_reset_compressor_evidence`). A
stuck message across a restart is still recovered, ~3 min after the first live
frame. Re-run of the replay: no false override left.

## F-03 — Load-dependent COP term (Medium)

**Observed:** at > 60 % modulation (cold mornings, up to 73 % in the data)
the model read ~20 % low on fresh-poll points; at ≤ 50 % it was within ±2 %.
Fit on 220 fresh-poll points (polled modulation at most 2 min old, stable
baseline):

```
lift = max(0, T_gen − T_source) + 22.3 + 0.70 · (Q − 7.1)      [K]
Q    = 7.1 + 0.186 · (mod − 30)                                  [kW_th]
```

The term is zero at 30 % modulation, so the low-load calibration of v0.5.0 is
unchanged. Bias at > 50 %: −0.18 → +0.01 kW; at ≤ 50 %: unchanged. Also
improves the DHW compressor phase (DHW modulation from the T_gen curve,
70 % at 50 °C). `SH_VALIDATED_MAX_MODULATION` raised 45 → 75 %, since the data
now covers up to 73 %; `model_in_range` therefore reads True up to 75 %.

The source temperature is still the configured option (16.5 °C default). The
low-load error was stable week by week (−2 … +1 %), so there is no sign of
borehole drift yet; to be revisited with measured brine temperatures.

---

## Test coverage

`python3 tests/run_all.py` → 5/5 suites, **394 checks** (v0.5.1: 368).
New group `test_v052_stuck_opmsg_and_load` (25 checks): field-case sequence
(normal stop, stale modulation inside the guard, fresh modulation → override,
modulation 0 ends it), guard window boundaries, guard reset by a new normal
stop, startup with first live 0, repeated 0 frames, restored 20053 without a
live reference, disconnect reset, no-20053 fallback, load term at 30 % and 70 %.
Updated v0.5.1 expectations: 70 % / 35 °C now 2.5–3.0 kW; `model_in_range`
boundary at 75 %; the boost-overlap out-of-range case uses 80 %.

## Residual risks / open items

- A truly cached modulation frame that arrives > 3 min after a stop would
  switch the compressor on until the next modulation poll (≤ 15 min, ~0.3 kWh).
  Not seen in the data.
- If 20053 sticks at 0 and modulation is not polled for 15 min, the start of
  the run is missed until the next modulation frame (the app/display usually
  increases polling, which shortens this).
- Space heating at 50–60 % modulation still ~−12 % on run medians, partly
  household loads in the baseline. Cold-weather calibration with measured
  brine temperatures (December) will refit the load term and the source
  temperature together.
- Space-heating flow temperatures above ~40 °C (very cold spell) can still be
  taken for tank charging (`DHW_REGIME_MIN_TGEN` 44 °C, unchanged).

## Deployment

Drop-in update; entity IDs, units, options and stored state unchanged. Energy
counters continue from their current values; the power sensor gains one
attribute (`opmsg_overridden`). Restart Home Assistant after copying the files.
