# Hoval CAN 0.5.4 — Field Audit: Live Compressor Modulation (DpId 30)

**Baseline:** Home Assistant Core 2026.9 (unchanged requirements)
**Predecessor:** 0.5.3
**Evidence:** reference installation, 10.5 days of cold-weather history
(daily mean outdoor 1–8 °C), 1-min house load from a reference electricity
meter, the compressor start counter (DpId 2080), a 2.2 h frame-level bus
capture, and minute replays of the history through v0.5.3 and v0.5.4.
Installation-specific data is kept out of the repository.

---

## Executive summary

Since the gateway changed its poll set (after a setpoint change in the vendor
app, see AUDIT_v0.5.3), the WEZ operating message (20053) has not been
received at all, and T_gen and the modulation (20052) arrive only every
15–30 min. v0.5.3's fallback prevented zero-power runs, but followed the
compressor **~9 min late at both start and stop** and used modulation up to
30 min old. The daily total came out right only because four errors of
±11 kWh (10 days) cancelled.

DpId 30 ("Heat Pump Power", decoded since v0.5.3) turned out to be the **live
compressor modulation**, polled every few seconds:

| Check | Result |
|---|---|
| vs every 20052 poll (n = 389) | within ±2 % in 98 % |
| meter step at 0 → > 0 | +1.35 kW median, > +0.7 kW in 98 % of 52 starts |
| meter step at > 0 → 0 | −1.23 kW median, < −0.7 kW in 90 % of stops |
| vs start counter (2080) | 52 starts vs 50 counted |
| poll interval | seconds in the field; max gap 165 s in the bus capture |

v0.5.4 makes DpId 30 the primary on/off **and** modulation source while it is
fresh (≤ `HP_POWER_FRESH_S` 300 s). The v0.5.3 chain (20053 → 20052) is
unchanged as the fallback.

| Replay, December (10.5 days) | v0.5.3 | v0.5.4 |
|---|---|---|
| minutes shown off while the compressor runs | 432 | 51 |
| minutes shown on while the compressor is off | 414 | 73 |
| SH runs vs meter, spread of run errors p10…p90 (n = 34) | −17 % … +17 % | **−10 % … +3 %** |
| SH runs vs meter, total | −2.8 % (errors cancel) | −4.4 % (model bias, see F-03) |

The remaining minutes are minute-grid alignment of the replay (DpId 30 is
sampled at the minute end, the reference at the start), not logic.
October/November replay (no DpId 30 in that data): v0.5.4 output identical to
v0.5.3, max difference 0.0 W.

---

## F-01 — On/off lags the compressor when 20053 is not polled (High)

With 20053 silent, v0.5.3 decided on/off from 20052, polled every 15–30 min:
start seen 9.3 min late (median, p90 14), stop 8.7 min late, plus 19 mid-run
gaps of ~10 min when no 20052 frame arrived within 20 min.

**Fix:** `heat_pump_active` checks `_hp_power_fresh_value` first (DpId 30
received within 300 s): > 1 % → on, else off. `onoff_source` reports
`heat_pump_power`. DpId 30 is not persistent, so a restart briefly uses the
v0.5.3 chain until the first frame (seconds).

## F-02 — Stale modulation, and the DHW curve on cold SH runs (Medium)

Space heating used the last 20052 value (up to 30 min old). Runs with
T_gen ≥ 44 °C (cold mornings, after a boost) count as the DHW regime and took
the DHW modulation curve (~70 %) instead of the real 30–50 %: +11.7 kWh in
10 days, cancelling the −10.7 kWh from stale SH modulation.

**Fix:** with a fresh DpId 30, the model uses it as modulation for space
heating **and** the DHW regime. The DHW curve and the run-start prior remain
only as fallback. The regime rule (T_gen ≥ 44) is unchanged for the heater
logic. New diagnostic `model_modulation`.

## F-03 — Cold-weather calibration bias (finding, NOT changed)

With the real modulation, steady minutes (5 931 points, 36 runs, 30–85 %,
T_gen 27–48 °C) show the model **~6 % low**, growing with T_gen:

| T_gen | 25–35 | 35–40 | 40–44 | 44–50 °C |
|---|---|---|---|---|
| model vs meter | −1 % | −9 % | −6 % | −10 % |

This is the signature of a colder source than the configured 16.5 °C — the
brine cools during the heating season. A free refit removes it (η 0.57,
approach 12 K, k_load 0.28) but would be wrong in October and summer, so it
waits for the measured brine temperature (December/January recalibration).
Correction to an earlier informal note: an analysis step had counted the
80 W pumps twice and reported this bias as −1 … −3 %.

---

## Test coverage

`python3 tests/run_all.py` → 5/5 suites, **449 checks** (v0.5.3: 427).
New group `test_v054_hp_power` (22 checks): field situation (20053 restored
0 and never live, 20052 lagging): immediate start and stop from DpId 30,
live value beats polled 20052, mid-run without 20052; DHW regime uses live
modulation; DpId 30 stale → v0.5.3 chain; value 1 = off; disconnect;
DpId 30 alone gives a known state; no stale-20053 warning while DpId 30 is
fresh, one warning when both are silent; diagnostics.
Frame-level replay of the real bus capture: DpId 30 source on 10 044 of
10 091 frames, never stale (max gap 165 s), no phantom run.

## Residual risks

- The gateway may stop polling DpId 30 too; then v0.5.3 behaviour (lagging
  fallback) applies automatically.
- T_gen arrives only every 15 min in the current poll set; its effect on the
  lift is small in space heating, larger at DHW starts.
- Calibration bias F-03 until the brine-based recalibration.

## Deployment

Drop-in update; entity IDs, units, options and stored state unchanged. Power
sensors now also refresh on DpId 30 frames (more frequent state changes
while the compressor modulates). Restart Home Assistant after copying.
