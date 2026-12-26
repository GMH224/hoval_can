# Hoval CAN 0.5.5 — Winter Calibration, Consistent COP, Optional Brine Sensor

**Baseline:** Home Assistant Core 2026.11 minimum (was 2025.12), run in 2026.12.3
**Predecessor:** 0.5.4
**Evidence:** reference installation, history exports late September – 26 December,
house load from a reference electricity meter, one own brine probe pair
(~9 h, 3 compressor runs). Installation-specific data is kept out of the repository.

## Results

Minute replay of the recorded history through both versions, compared with the
metered steady segments (618 segments, 189 runs):

| | v0.5.4 | v0.5.5 |
|---|---|---|
| Space heating, Sep–Nov (121 runs) | −2.9 % | 0.0 % |
| Space heating, 6–16 Dec (35 runs) | −2.9 % | 0.0 % |
| Space heating, 16–26 Dec (34 runs) | −1.0 % | +1.9 % |
| Hot water (8 runs) | −6.3 % | −3.5 % |
| Modulation 0–32 / 32–45 / 45–60 / > 60 % | −2.1 / −2.1 / −2.7 / −5.2 % | +0.8 / +0.8 / +0.2 / −2.4 % |

On/off decisions are identical in every replayed minute; running power ratio is
1.029–1.030 throughout. The calibration uses the same periods, so this shows
consistency, not an independent forecast.

## F-01 — Power reads low (corrected; replaces AUDIT_v0.5.4 F-03)

F-03 reported "~6 % low". It used the 30th percentile of the house load as
baseline, which makes the heat pump look ~75 W too big. With the median before
and after each run, interpolated, plus the ~50 W heating pump that runs through
the pauses, the model was 1–3 % low. The sharp meter step at compressor stop,
an independent method, agrees. **Fix:** `MODEL_ETA` 0.795 → 0.772. A refit of all
three constants was not better on held-out periods and was rejected.

## F-02 — COP sensor inconsistent with the power (Medium)

The sensor used a stand-alone formula, updated only on 15-min polls, and read
15–20 % high in space heating (5.35 median, 16–26 Dec). **Fix:** heat output /
total power of the same model. Against the unit's reported heat (polls from the
same run): 4.52 vs 4.55 (16–26 Dec), 4.41 vs 4.43 (6–16 Dec).
Removed: `calculate_cop`, its constants, option `cop_approach_k_c`.

## F-03 — Heating pump missing between compressor runs (Low)

Metered step ~50 W when the circuit demand starts with the compressor off, for
4–6 h/day. **Fix:** `heating_pump_active` (adds DpId 2051 == 1). Status 4 shows
no step and is not counted. Passive cooling and the brine pump are unchanged.

## F-04 — Optional measured brine temperature (new)

Shifts the model anchor by min(0, brine − 11.5 °C), cap −8 K; settled readings
only, 24 h hold, frozen/implausible rejection, °F conversion. No sensor → output
identical to the plain model (test). Replaying the available brine data changes
power by at most 7.5 W, as intended (brine at the reference). A constant 8.5 °C gives +6.3 %
power, −6.3 % COP. Entering the real brine as source temperature instead
would read 5–10 % high, hence the relabelled option.

## Test coverage

`python3 tests/run_all.py` → 5/5 suites, **478 checks** (v0.5.4: 449).

Additionally run inside a real Home Assistant 2026.12.3 core against a simulated
gateway: setup through the config flow, reload with options stored by v0.5.4,
power / pump / COP states, options form rendering, selecting and clearing the
brine sensor, sensor failure, diagnostics, unload. No warnings or errors from
the integration, no byte written to the gateway. All 60 unique IDs and entity IDs on a fresh
setup are identical to v0.5.4.

## Residual risks

- The brine slope (~2.4 % per °C) is model physics, unconfirmed with cold brine.
- No frost in the data (coldest ~0 °C). Above 60 % modulation and hot water rest
  on few runs.
- Heat output, and so the COP level, rests on the unit's own estimate; a rough
  tank balance suggests 10–15 % less.
- If DpId 30 goes silent, a stop can be seen up to 20 min late; a drifting brine
  reading could then be taken over (only ever reduces the correction).

## Deployment

Drop-in update, restart Home Assistant. COP history steps down, daily energy
rises ~4 %. Keep the model source temperature at its current value.
