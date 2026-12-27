# Hoval CAN 0.5.7 — Calibration Against the House Meter

**Baseline:** Home Assistant Core 2026.11 minimum, run in 2026.12.3
**Predecessor:** 0.5.6

## Scope

New: nightly comparison of the electrical model with a house load sensor, five
sensors, minute log, wear status, optional automatic correction (default off),
options form in two pages. No change to decoding, on/off detection, the model
constants, COP, passive cooling, monthly figures or the health index.

## Findings during development

**F-01 — One meter reading per minute is not enough.** The first build took a
snapshot. On the same recorded data the mean over the minute lowers the
uncertainty of the heating result from 0.62 to 0.45 %. Fixed (`MinuteMean`).

**F-02 — Values shown too early.** Sixty jumps can come together within four
days. Added: at least 10 different days, and high speed only together with
heating.

**F-03 — Late compressor speed.** Autumn data with polled speed gave a high-speed
deviation of about −50 %. Starts at high speed and speed changes now need the
live speed.

**F-04 — Minutes lost at shutdown.** A write cancelled by the shutdown of Home
Assistant dropped up to 10 minutes. The lines are now handed to the final write.

**F-05 — Notice at the limit.** Once at its limit the correction reported "not
better" instead of "limit reached". Fixed.

**F-06 — Sensor picker.** Filtered by unit (W, kW), not by device class, because
some meter integrations do not set one. The filter exists in 2026.11.

## Verification

- `python3 tests/run_all.py` → 7/7 suites, **651 checks** (v0.5.6: 531).
- Real Home Assistant 2026.12.3 core with recorder and a simulated gateway: both
  option pages, refusal of a correction without house sensor, real minute timer,
  33 days with a month change, statistics, notification, reload, diagnostics,
  shutdown, upgrade with options stored by an older version. No byte written to
  the gateway.
- Replay of 6–26 December (29,582 minutes): power and COP identical to v0.5.6 in
  every minute.
- Same data, deviation meter − model with a 50 W heating pump: heating
  0.0 ± 0.6 %, high speed +1.1 ± 0.9 %, hot water +1.4 ± 0.6 %.
- Hidden known deviations in recorded house load (200 trials, live code, meter as
  one-minute mean): heating within 0.7 % in 90 % of the 30-day periods in which a
  value is shown, high speed 1.6 %, hot water 1.2 %.

## Residual risks

- The hidden-deviation test uses a perfectly switching heat pump; real errors can
  be somewhat larger. Frost and warm summer brine have not been measured.
- Starts and stops evaluated separately differ by 2.0 % (+1.8 ± 1.1 % and
  −0.2 ± 0.5 %), at the limit set for the winter test. This is within the
  uncertainty, and one reason why the correction is off by default.
- A large consumer that always switches together with the heat pump would be
  counted as heat pump.
- Wear limits come from a simulation.
- A crash (not a shutdown) can lose up to 10 minutes of the log and the day's
  coverage count.
