# Hoval CAN 0.5.8 — Data for the Health Index, Brine Monitor

**Baseline:** Home Assistant Core 2026.11 minimum, run in 2026.12.3
**Predecessor:** 0.5.7

## Scope

More columns in the minute log, recalculation when formula or settings change,
permanent record of sudden changes, mark on neighbouring jumps, brine monitor (new
entity), unknown operating state in the health index, diagnostics without address
and with values that have no entity. No change to decoding of existing entities,
model constants, COP, passive cooling or the statistics of the health index.

## Origin of the changes

An external method review of the health functions (28 Dec 2026) was checked against
code and recorded data.

| Finding | Decision |
|---|---|
| Missing operating state treated as idle or heating | confirmed, fixed |
| Sudden change disappears from the status | confirmed, now recorded |
| Formula versions | confirmed, recalculation added |
| Reject overlapping jumps | tested and declined: 40 % fewer jumps, heating changes by 0.1 points, uncertainty at high speed doubles. Marked instead |
| Fixed source temperature in the health index | confirmed; needs a winter of data, now logged |
| Repeated samples | not relevant in practice (56–72 heat values a day) |

## Findings during development

**F-01 — Wrong pump setting.** A heating pump of 50 W had been recommended for the
reference installation. Pump display and 12 clean steps of the house meter (median
39.5 W) show 40 W. Minutes logged with the wrong value are corrected by the
recalculation.

**F-02 — Speed changes shortly before the nightly run.** The last 30 instead of 16 minutes
now wait for the next night, so that a neighbour is always seen.

**F-03 — Mixed columns.** A file written by two versions gets a second header line;
without it the new lines of the update day would have been unreadable.

## Verification

- `python3 tests/run_all.py` → 8/8 suites, **713 checks** (v0.5.7: 651).
- Replay of 6–26 December (29,582 minutes): power and COP identical to v0.5.7 in
  every minute.
- Recorded December data recalculated with 40 W: heating −0.6 ± 0.5 %, high speed
  +0.8 ± 1.0 %, hot water +1.1 ± 0.6 %.
- 420 days of minute log: recalculated in 5 s with 80 MB.
- Real Home Assistant 2026.12.3: v0.5.7 with data and 50 W, update to v0.5.8 on the
  same configuration, change to 40 W (0.85 → 0.02 % in the synthetic data), all 74
  entities keep their ids, brine monitor through all states, one notification,
  reload, diagnostics without address. No byte written to the gateway.

## Residual risks

- The brine limits are provisional and have never been reached in reality.
- 29050, 2081 and 60/254/22 are interpreted from one recording with the compressor
  off. They are only logged.
- With the minute log switched off, a change of settings discards the old jumps.
- On systems that never send a heating circuit or hot water status, the health
  index now stays without data instead of guessing.
