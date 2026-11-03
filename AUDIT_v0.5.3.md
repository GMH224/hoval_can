# Hoval CAN 0.5.3 — Field Audit: Silent Datapoints, On/Off From Fresh Evidence

**Baseline:** Home Assistant Core 2026.9 (unchanged requirements)
**Predecessor:** 0.5.2
**Evidence:** reference installation, ~6 weeks of heating-season history (two
exports), 1-min house load from a reference electricity meter, the device's
own compressor start counter (DpId 2080), a 2.2 h frame-level bus capture, and
minute-by-minute replays of the history through the real coordinator code of
v0.5.1, v0.5.2 and v0.5.3. Installation-specific data is kept out of the
repository.

---

## Executive summary

v0.5.1 and v0.5.2 both showed **0 kW for a running compressor** in the field.
The root cause is not the power model: the integration trusted a datapoint
that had silently stopped updating.

- The gateway, not the integration, decides which datapoints are polled on the
  bus. A **room-setpoint change in the vendor app** changed that set: from the
  same minute on, the modulation and flow temperature were polled far more
  often, and the WEZ operating message (DpId 20053) — the on/off source since
  v0.5.0 — kept its last value (0) for hours while the compressor ran. The
  compressor's own start counter, the polled modulation (39–50 %) and the
  meter (+1.4 kW) all showed the run.
- Home Assistant history records only changes, so a value that stops arriving
  looks exactly like a value that stays constant. Every version since v0.5.0
  had this blind spot. v0.5.2's override needed a *live* 0 frame after a
  restart before it could act — so after the upgrade restart, with 20053 no
  longer polled, it never acted. That restart rule was tested on the wrong
  assumption (that 20053 keeps arriving).

v0.5.3 tracks **when every datapoint was last received** (every frame, changed
or not) and decides on/off only from fresh evidence:

| 20053 | Modulation (20052) | Compressor |
|---|---|---|
| fresh (≤ 5 min), 1 | — | on |
| fresh, 0 | fresh frame > 1 % ≥ 3 min after the live stop | on (v0.5.2 override) |
| fresh, 0 | otherwise | off |
| stale or never received | fresh (≤ 20 min) | modulation > 1 % |
| stale | stale | off |

Replay results (same data, all versions; the frozen interval is the 106 min
of the field event covered by the export, meter excess 2.71 kWh):

| Scenario | v0.5.1 | v0.5.2 | v0.5.3 |
|---|---|---|---|
| 20053 stops being polled | 0.00 kWh | 2.79 kWh | 2.72 kWh |
| 20053 keeps arriving as 0 | 0.00 kWh | 2.79 kWh | 2.79 kWh |
| 20053 stops + HA restart during the run (the field case after upgrading) | 0.00 kWh | **0.52 kWh** | **2.21 kWh** |
| Rest of the data: on/off minutes different from v0.5.1 | — | 3 | 3 (a real start, 2 min early in v0.5.1) |
| Real bus capture (2.2 h, real poll cadence): on/off source | — | — | 20053 for every frame, no fallback |

---

## F-01 — On/off from a datapoint that can go silent (Critical)

**Observed:** 92 of 93 compressor starts in 10 days matched 20053 within about
a minute; the remaining start (after the app setpoint change) never appeared.
The decoded-datapoint rate fell from ~45/min to ~40/min at the same time;
modulation updates rose from ~1/h to ~8/h and flow temperature from ~7/h to
~35/h. HA cannot show whether 20053 still arrived; both failure shapes are
therefore covered: 20053 silent, and 20053 arriving as 0.

**Fix (`coordinator.py`):**
- `_rx_at[dp]` = receive time of the last frame for every decoded datapoint
  (injectable clock `_now`). Cleared on disconnect.
- `_fresh(dp, max_age, grace)`: a value without a receive time (restored at
  startup, carried over a reconnect) counts as fresh only for 20053 and only
  during the first `OPMSG_FRESH_S` after the connection came up — the startup
  behaviour of v0.5.x. A restored modulation is never evidence of running.
- `heat_pump_active` follows the table above. Constants: `OPMSG_FRESH_S` 300 s
  (4× the 75 s poll), `MODULATION_FRESH_S` 1200 s (poll ~900 s; max gap in the
  capture 901 s), `OPMSG_STALE_WARN_S` 600 s.
- New `onoff_source` (`operating_message`, `modulation_override`,
  `modulation`, `stale`, `none`) in diagnostics and as an attribute of
  *Heat Pump Electrical Power*. `opmsg_overridden` now means "running although
  20053 says 0" (override or fallback). Diagnostics also show the age of every
  model input (`input_age_s`).
- A WARNING is logged once when 20053 has not been received for 10 min while
  other model inputs keep arriving; an INFO when it returns.

**Accepted limits:** with 20053 silent, a stop is seen at the next modulation
poll (≤ 15 min; ≤ ~0.3 kWh per stop), and a start likewise. After a restart
with 20053 silent, the first 5 min (grace) use the restored value.

## F-02 — Space-heating modulation before the first poll of a run (Medium)

Modulation is polled every ~15 min. Until the first poll of a run, the model
used the stored value — usually 0 from the stop poll, i.e. the 30 % floor.
Over 151 metered run starts this read **19 % low** for those minutes (26.7 kWh
metered). Priors tested on the same minutes:

| Prior | Energy error | Per-run error |
|---|---|---|
| 30 % floor (v0.5.2) | −19 % | 35 Wh |
| previous SH run's **first** polled modulation | **−7 %** | **31 Wh** |
| previous SH run's maximum | −2 % | 36 Wh |
| this run's first poll (not knowable in advance) | −10 % | 25 Wh |

**Fix:** `_sh_modulation()` uses the previous space-heating run's first polled
modulation until this run's first poll. DHW runs don't set it; an unknown run
start (restart mid-run) keeps the stored value.

## F-03 — DpIds 30 and 34 never decoded (Low)

*Heat Pump Power* (30) and *Operating Status* (34) are sent only from
function group 60/254, which the parser drops as a time-schedule block. They
showed "Unknown" since that filter was added. **Fix:** inside a schedule
group, a datapoint is accepted only if it declares exactly that group as its
`source` (now set for 30 and 34); every other datapoint there is still
dropped. Their meaning is not yet confirmed (both read 0 with the compressor
off); they feed no derived value.

## F-04 — Replay harness errors in the v0.5.2 audit (Low, documentation)

1. The run comparison subtracted the 24 W standby from replays that never
   contained it: the v0.5.2 space-heating errors were ~2 points too negative.
2. HA history has no repeat frames; v0.5.3 replays synthesise the normal poll
   cadence (20053 and T_gen every 75 s, modulation every 900 s, a change
   replacing the poll it falls on). Without the "change replaces the poll"
   rule a stale repeat produced a phantom heater; fixed in the harness, not a
   code issue.

The replay without standby matches the live energy sensor (live − replay =
24 W, the standby, over 8 days).

---

## Accuracy after v0.5.3 (whole-run energy against the meter)

Space heating, quiet runs, whole run including start and stop:

| Period | n | v0.5.1 | v0.5.2 | v0.5.3 |
|---|---|---|---|---|
| Sep–Oct | 92 | −7.4 % | −6.4 % | **−5.1 %** |
| Oct–Nov | 61 | −11.6 % | −10.1 % | **−8.8 %** |

DHW charges incl. heater: boosts (7) −5.5 … −6.6 % → −4.5 … −5.1 %; normal
charges (7) −19 … −22 % → −14 … −18 %. The remaining bias (space heating
−5 … −9 %, normal DHW charges ~−15 %, where the DHW modulation curve is
steeper than the polled values) is calibration and goes into the December
recalibration together with measured brine temperatures. Daily heat-pump
energy rises ~+1.5 % against v0.5.2 outside of silent-datapoint periods.

## Test coverage

`python3 tests/run_all.py` → 5/5 suites, **427 checks** (v0.5.2: 394).
New group `test_v053_freshness` (33 checks): field sequence (normal run, live
stop, 20053 goes silent, restart seen from modulation, hours of fallback,
stop), 20053 frozen at 1 (no phantom run), nothing fresh, v0.5.2 behaviour
with fresh 20053, startup grace and its end, disconnect, warning/info once,
modulation prior (record, use, replace, DHW excluded, unknown start), parser
30/34 and source filter, diagnostics. Restart tests of v0.5.1/v0.5.2 now
connect the coordinator like a real start (the grace window needs it).

## Residual risks / open items

- With 20053 silent, starts and stops are seen with up to ~15 min delay.
- Validation in the field: a sniffer capture of ≥ 24 h including deliberate
  setpoint changes in the app and use of the unit display, replayed through
  this code. HA history alone cannot show silent datapoints.
- Calibration items above (December).

## Deployment

Drop-in update; entity IDs, units, options and stored state unchanged. The
heat-pump power sensor gains the attribute `onoff_source`. Restart Home
Assistant after copying the files.
