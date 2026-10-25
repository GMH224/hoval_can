# Hoval CAN 0.5.1 — Field Audit: Boost Charges, Compressor Job, Quality Scale

**Baseline:** Home Assistant Core 2026.9 (unchanged requirements)
**Predecessor:** 0.5.0
**Evidence:** reference installation in the heating season — 1-min house-load
series from a reference electricity meter, Hoval CAN history, and a minute-by-
minute replay of that history through the real coordinator code (v0.5.0 vs
v0.5.1). Installation-specific data is kept out of the repository.

---

## Executive summary

v0.5.0 under-counted every boost (legionella) charge once space heating was
active, by 18–36 % per charge. Root cause: the heater rule assumed the
compressor is idle while the heater runs. On the bus the controller restarts
the compressor **for the house** while the heater finishes the tank, with the
DHW status still at 8. v0.5.1 decides which job the compressor is doing from
the heat-generator temperature and a per-charge hand-over latch, and lets the
heater run alongside space heating.

Replay results (same data, both versions, against the meter):

| Unit | n | v0.5.0 | v0.5.1 |
|---|---|---|---|
| Space-heating runs (three exports) | 123 | −3.7 … −6.8 % | **identical** |
| Normal DHW charges | 4 | −5 … −10 % | −5 … −8.5 % |
| Boost charge, clean baseline | 1 | −35.5 % | **−3.5 %** |
| Boost charge, noisy baseline | 1 | −17 % | +6 % |
| Mixed heating→DHW run (status lag) | 1 | −20 % | **−6 %** |

No regression: every space-heating run replays to the same kWh in both versions.

---

## F-01 — Heater dropped during boost + space-heating overlap (High)

**Observed pattern** (two metered boost charges): compressor charges the tank
to ~52 °C (T_gen 52–59 °C) → stops → heater on (+4.2 kW) → compressor restarts
with T_gen 28–35 °C and rising flow temperature (space heating) while the tank
keeps rising to 62 °C → house load 5.8–6.4 kW = heater + compressor.

**v0.5.0 behaviour:** `electric_heater_on` required `not heat_pump_active`, so
the heater read OFF for the 30–40 min overlap; `heat_pump_total_kw` used the
DHW formula because status was 8 (≈ 2.0–2.3 kW instead of ≈ 1.1–1.5 kW).

**Fix:** new `compressor_on_dhw` property; heater condition 4/5 rewritten (see
`coordinator.electric_heater_on`). The compressor term uses the SH formula when
the compressor is heating the house during a charge.

## F-02 — DHW status lags a heating→DHW switch by ~10 min (Medium)

Status 2052 is polled; T_gen (DpId 7, ~75 s) jumps from ~31 °C to ≥ 46 °C
within 1–2 min of the valve switch. v0.5.0 kept the SH formula until the
status arrived. **Fix:** compressor on & T_gen ≥ `DHW_REGIME_MIN_TGEN` (44 °C)
⇒ tank. Space heating never exceeded 37.5 °C in the data (outdoor down to
~6 °C); revisit the threshold if a very cold spell pushes flow temperatures
above ~40 °C.

## F-03 — Restart edge cases (found during development, fixed before release)

1. *Fallback firing in a live compressor phase.* The tank ≥ 50 °C restart
   fallback could declare a hand-over while the compressor was still charging
   (tank 50–52 °C) if T_gen was unknown. Now the fallback only applies when the
   charge's compressor phase was **not** observed (`_dhw_compressor_ran` False).
2. *Space heating counted as the tank phase after a restart.* After a restart
   mid-boost with the compressor heating the house, the first live frame set
   `_dhw_compressor_ran`, disabling the fallback and switching the heater off.
   Now only tank-charging compressor time (`compressor_on_dhw`) sets the latch.

Both are pinned by tests (`test_v051_regime_heater`).

## F-04 — `PARALLEL_UPDATES` not declared (Low, quality scale)

Added `PARALLEL_UPDATES = 0` to `sensor.py` and `binary_sensor.py`. All model
entities are push-updated; the polled diagnostic sensors read in-memory
coordinator state only (no I/O), so no limit is needed. AST-checked in tests.

## F-05 — Stale documentation (Low)

README *Electric Heater Detection* and the binary-sensor docstring still
described the v0.4 rule after v0.5.0. Updated; CLAUDE.md subscription table
updated to `MODEL_INPUT_DPIDS`.

---

## Test coverage

`python3 tests/run_all.py` → 5/5 suites, **368 checks** (v0.5.0: 344).
New group `test_v051_regime_heater` (24 checks): full boost sequence incl.
SH restart during the heater phase, SH formula during overlap, out-of-range
flag during overlap, latch reset, status-lag switch, 47 °C tail with SH
restart, both restart cases, `PARALLEL_UPDATES` on both platforms.

## Residual risks / open items

- At > 50 % modulation space heating reads ~9 % low on average (0 … −20 %,
  7 runs). Load-dependent COP term planned once cold-weather data covers a
  wider modulation range. `model_in_range` flags these periods.
- Restart at the very start of a boost with a tank already ≥ 50 °C could show
  the heater ON for the 1–3 min until T_gen passes 44 °C. Accepted (≤ 0.2 kWh).
- If the controller ever switches tank→house without stopping the compressor,
  the hand-over is only recognised at the next stop (not observed so far).

## Deployment

Drop-in update; entity IDs, units, options and stored state unchanged. Energy
counters continue from their current values. Restart Home Assistant after
copying the files.
