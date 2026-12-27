# Hoval CAN 0.5.6 — Monthly Figures, Calibration Date

**Baseline:** Home Assistant Core 2026.11 minimum, run in 2026.12.3
**Predecessor:** 0.5.5

## Scope

New: seven monthly sensors, one long-term statistics row per month and figure,
optional brine outlet sensor, *Last Calibration* date entity. No change to
decoding, on/off detection, the electrical model, the live COP, passive cooling
or the health index.

## Findings and design decisions

**F-01 — Dating the value.** Home Assistant's own hourly statistics would file a
value published on 1 February under February and repeat it 672 times. The sensors
therefore have no `state_class`; the tracker writes one row itself, dated in the
last local hour of the month. Closing at the month change instead of at 23:59
means a restart around midnight cannot lose the month.

**F-02 — Lost or repeated writes.** All closed months are offered again once after
each start. The recorder replaces a row with the same start time, so the result is
idempotent (verified in a real recorder: two months, reload, still two rows).

**F-03 — Doubtful values.** Fewer than 20 observed days, under 5 h of settled
brine or under 5 kWh of electricity give Unknown and no row. Heat unknown → the
electricity of that interval is left out too, otherwise the COP would be biased.

**F-04 — Brine during passive cooling.** Left out: the heat flow is reversed and
would blur the trend of the ground.

**F-05 — Recorder load.** State changes once a month, attributes once a day.

## Verification

- `python3 tests/run_all.py` → 6/6 suites, **531 checks** (v0.5.5: 478).
- Real Home Assistant 2026.12.3 core with recorder and a simulated gateway: config
  flow, options with both sensors, upgrade with options stored by an older
  version, two month changes, hourly and monthly statistics queries, reload,
  `date.set_value`, diagnostics, unload. No byte written to the gateway.
- Replay of 16–26 December: power and COP identical to v0.5.5 in every minute.
  Monthly model on the same data: COP heating 4.66, hot water 3.61, total 4.57,
  with electric heater 4.30; brine 11.5 / 8.3 °C, difference 3.1 K (3 runs).

## Residual risks

- COP figures are modelled: they show conditions, not wear (see README).
- A crash (not a shutdown) can lose up to 5 minutes of the open month.
- The month in which the update is installed is usually incomplete → Unknown.
