# CLAUDE.md — Hoval CAN Integration Developer Context

Version 0.5.8. Local-push HA integration for Hoval heat pumps via WLAN Gateway.
Minimum Home Assistant: 2026.11. Verified in a real HA 2026.12.3 core.
Read-only. TCP port 3113, proprietary CAN-BUS stream.
Reference installation: Hoval UltraSource T comfort (13), B0/W35 13.3 kW,
ground-source borehole (no CAN datapoint for brine temp). Installation- and
household-specific facts live in CONFIDENTIAL.md — never committed (.gitignore).

---

## v0.5.0–0.5.5 electrical model (supersedes "Dynamic COP" for all energy values)

Calibrated against a reference electricity meter; see README changelog v0.5.0
and CONFIDENTIAL.md (data sources, entity names, dates).
- v0.5.4: DpId 30 (`DP_HP_POWER`, "Heat Pump Power", group 60/254) = LIVE
  compressor modulation, polled every few seconds. Fresh (≤ `HP_POWER_FRESH_S`
  300 s) → primary on/off (> 1 %) AND model modulation (SH and DHW regime);
  `onoff_source` = `heat_pump_power`, diagnostic `model_modulation`. Not
  persistent. Else the v0.5.3 chain below. Field poll set since the app
  setpoint change: 20053 never, T_gen and 20052 every 15–30 min.
- v0.5.5 calibration: `MODEL_ETA` 0.772 (= 0.795/1.03). `model_elec_kw` INCLUDES
  the pumps — never add them on top in analyses. Metering method that works:
  median house load before AND after a run, interpolated, + heating pump (then taken as 50 W, really 40 W)
  (it runs through the pauses, so the baseline hides it). A 30th-percentile
  baseline makes the heat pump look ~75 W too big (source of the withdrawn
  "6 % low" finding, AUDIT_v0.5.4 F-03).
- v0.5.5 brine sensor (`CONF_BRINE_ENTITY`, optional): anchor shift
  `brine_correction_k` = min(0, brine − `BRINE_REF_C` 11.5), cap −8 K.
  `source_temp_c` (16.5) is an ANCHOR, not a temperature: never put the real
  brine there (+5…10 %). One-sided because autumn brine (~13) needed nothing.
  Taken in `_update_brine` on model input frames after `BRINE_SETTLE_S` of
  running; held `BRINE_HOLD_S`; frozen check uses `last_reported`. Slope is
  physics only → check with cold brine (attribute
  `total_without_brine_correction_kw`; attributes are not in HA CSV exports,
  recompute offline from the raw sensors).
- v0.5.5 heating pump: `heating_pump_active` = `pumps_active` or DpId 2051 == 1.
  Status 4 shows no pump step → not counted.
- On/off (v0.5.3, `heat_pump_active`): ONLY FRESH EVIDENCE. `_rx_at[dp]` = receive
  time of every frame (changed or not; clock `_now`, cleared on disconnect).
  20053 fresh (≤ `OPMSG_FRESH_S` 300 s; restored value gets that grace after
  connect) → 1 on / 0 off unless the v0.5.2 override below. 20053 stale →
  modulation if fresh (≤ `MODULATION_FRESH_S` 1200 s; restored never counts).
  Nothing fresh → off. `onoff_source` attribute/diagnostics. WHY: the gateway
  chooses what it polls; a setpoint change in the vendor app left 20053 frozen
  at 0 for hours while the compressor ran. HA history only records changes —
  replays must synthesise poll repeats (75 s / 900 s, a change replaces the
  poll it falls on) and validation needs a frame-level capture.
  v0.5.2 override (fresh 20053 == 0): a modulation frame > 1 % that arrived
  ≥ `OPMSG_OVERRIDE_GUARD_S` (180 s) after the last LIVE switch to 0 → on; a
  modulation frame ≤ 1 % ends it. `opmsg_overridden` = running although 20053
  says 0. 29051 is NOT evidence (holds stale values after stops); 2053 is a
  day/night schedule (1 from ~05:30 to ~20:30), NOT compressor state.
- SH modulation (v0.5.3 `_sh_modulation`): before the first poll of a run,
  the previous SH run's first polled modulation (`_sh_mod_prior`); unknown run
  start → stored value.
- Parser (v0.5.3): inside SCHEDULE_GROUPS a DpId passes only if its `source`
  equals that group (30, 34 from 60/254).
- Model (v0.5.2): lift = max(0, T_gen − T_src) + 22.3 + `MODEL_LOAD_K`·(Q − 7.1),
  `MODEL_LOAD_K` = 0.70 K/kW_th (fit on fresh-poll points up to 73 %);
  `SH_VALIDATED_MAX_MODULATION` = 75.
- `coordinator.heat_pump_total_kw` → `const.model_elec_kw(mod, t_gen, source_temp)`;
  `compressor_elec_kw` = total − brine − heating pump options. All HP/Total
  power+energy sensors use it and subscribe to `MODEL_INPUT_DPIDS`.
- Compressor job (v0.5.1, `compressor_on_dhw`): tank if T_gen ≥ `DHW_REGIME_MIN_TGEN`
  (44 °C) or (status 8 and no hand-over yet); otherwise house. DHW modulation from
  `DHW_MODULATION_CURVE(T_gen)`; SH from polled 20052, floored at 30.
- Heater rule (v0.5.1): status 8 & setpoint ≥ 55 & tank < setpoint & hand-over
  (`_dhw_handover_done`, or tank ≥ 50 when the compressor phase was not observed,
  i.e. after a restart) & not `compressor_on_dhw`. The compressor MAY run for space
  heating at the same time — v0.5.0 required it off and lost the heater during
  boost+heating overlap (−18 % / −36 % per boost; fixed: +6 % / −4 %).
- Latches: `_dhw_compressor_ran` counts only tank-charging compressor time;
  `_dhw_handover_done` = ran then stopped; both reset when status leaves 8.
- `PARALLEL_UPDATES = 0` on sensor + binary_sensor (push / in-memory polls).
- Parser: `HovalSensorDescription.source=(fg, fn)` filters colliding DpIds
  (group field = fg<<8 | fn; LE frames mask 0x8000).
- Open: slope of the brine correction and frost behaviour — next export with
  cold brine. Replay harness: feed history events through `_update_dp` with an
  injected `co._now`; emulate restarts via `_set_connected(False)`.
- Bus facts (passive capture, reference installation): 23002/23003/84/85 never requested
  by the gateway → unavailable passively; 29051/20052 polled every ~15 min;
  7, 2053, 20053 every ~75 s; Hoval 23009 read ~1/3 below the meter.

---

## Frame protocol (reverse-engineered, May–June 2026)

```
[FF 01] [3B hdr] [2B unit_id BE] [1B cmd] [2B group_id BE] [2B dp_id BE] [value] [FF 02]
```

| Cmd  | Name | Action |
|------|------|--------|
| 0x42 | READ-RESP BE | Decode — big-endian value |
| 0x62 | READ-RESP LE | Decode — little-endian from room display (skip byte 10, decode bytes 11-12) |
| others | — | Ignore |

0x62 only carries data when `group_id & 0x8000`.
Schedule groups 15614/15922/15923/15924 skipped. DpIds 64000-64050 skipped.

TypeName bytes: U8/S8=1, U16/S16/LIST=2, U32/S32=4, S64=8.
Null sentinels: U16=0x8000, S16=−32768, U32=0x80000000/0xFFFFFFFF, S32=−2147483648, any=all-FF.

---

## Key DatapointIds

| DpId | Key | Entity | Type | Notes |
|------|-----|--------|------|-------|
| 7 | heat_gen_temp | `sensor.hoval_can_heat_generator_temperature` | S16 dec=1 °C | **COP input**; persistent (v0.3.0) |
| 20052 | compressor_modulation | `sensor.hoval_can_compressor_modulation` | U8 % | **COP input**; drives `heat_pump_active`; persistent (v0.3.0) |
| 29051 | current_heating_power | `sensor.hoval_can_current_heating_power` | U32 dec=1 kW | Energy integration; persistent (v0.3.0) |
| 2052 | status_dhw | `sensor.hoval_can_status_dhw` | U8 | 8=charging → heater detection; persistent (v0.3.0) |
| 2051 | status_heating_circuit | `sensor.hoval_can_status_heating_circuit` | U8 | 9=passive cooling → `passive_cooling_on`; persistent (v0.3.0) |
| 2053 | status_heat_pump | `sensor.hoval_can_status_heat_pump` | U8 | Decoded, persistent (v0.3.0); not yet consumed by a derived property |
| 4 | dhw_temp | `sensor.hoval_can_dhw_temp` | S16 dec=1 °C | Heater detection; persistent (v0.3.0) |
| 1004 | dhw_setpoint | `sensor.hoval_can_dhw_setpoint` | S16 dec=1 °C | Heater detection; persistent (v0.3.0) |
| 23009 | total_wez_electrical_energy | … | U32 dec=3 MWh | Hardware counter; persistent; **health PF denominator (v0.3.2)** — 1 kWh quantisation |
| 2080 | wez_switch_cycles | `sensor.hoval_can_wez_switch_cycles` | U32 counter | **Health CycleRate input (v0.3.2)**; added to PERSISTENT_DPIDS in v0.3.2 |
| 2 | flow_temp | `sensor.hoval_can_flow_temperature` | S16 dec=1 °C | **Health T_sink (v0.3.2)** — Carnot term; DpId 7 is the cross-check witness |
| 502 | active_heating_program | `sensor.hoval_can_active_heating_program` | STR | **Health mode gate (v0.3.2)** — "Sommer"/"Standby" excludes SPACE_HEATING_ACTIVE |

"Persistent (v0.3.0)" = in `PERSISTENT_DPIDS`: both entity-level restore
(`HovalPersistentSensor`) AND seeded into `coordinator._data` via the Store
before the sensor platform loads — see "Restart persistence" below.

Modbus register ≠ DatapointId (different address spaces). E.g. Modbus reg 19484 → DpId 9058.

---

## Monthly figures (v0.5.6, monthly.py)

`MonthlyModel` (pure) + `MonthlyTracker` (60 s timer, own Store `…_monthly`).
One external statistics row per month and figure, start = last LOCAL hour of the
month (`last_hour_of`). Rows are offered again once per start; same start time =
overwritten, never duplicated. The sensors have NO state_class on purpose (HA
would store the January value hourly under February). Attributes refresh daily.
Compressor-only brine readings: passive cooling reverses the heat flow and would
blur the ground trend. External statistic ids are domain-global: second entry
gets `_<entry_id>` appended. `date.py` = Last Calibration, stored in the same Store,
user note only. Dashboard 3.1 reads `hoval_can:monthly_*` directly.
When testing in a real HA core, run from a folder WITHOUT its own
`custom_components` (the current directory wins over the config directory).

## Calibration (v0.5.7, calibration.py + calibration_tracker.py)

`calibration.py` = pure maths (no HA, no numpy, runs in the executor).
`calibration_tracker.py` = HA glue, created ONLY when `CONF_HOUSE_ENTITY` is set
(then also five entities). Watch mode = `CONF_AUTO_CORRECTION` off (default):
`coordinator.calibration_factor` is exactly 1.0.
- `heat_pump_reference_kw` = model without correction; `heat_pump_total_kw` =
  reference × factor. Jumps, deviations and wear ALWAYS use the reference. Never
  calibrate against the corrected value, it would hide wear.
- Jump: median of minutes −8…−3 vs +3…+8. σ = 0.03 + 0.5·min(noise, 0.6);
  likelihood 75 % N(σ) + 25 % N(0.8 kW), solved by EM, errors clustered by day.
  A plain filter (cut by standard deviation) was no better than no filter.
- The heating pump runs in pauses (`Minute.pump`): it is subtracted from every
  start/stop. 10 W wrong ≈ 0.8 % in the heating result.
- House load = time-weighted mean over the minute (`MinuteMean`), not a snapshot
  (0.45 instead of 0.62 % uncertainty on the same data). Negative values = meter
  and inverter out of step → not used.
- Solar ≥ 2 kW → jump not used: 3–5 % low there in autumn data. A battery sensor
  is not needed as long as the house sensor covers grid + all inverters.
- Speed changes and starts at high speed need the LIVE speed (DpId 30); the
  polled one arrives up to 20 min late and gave a nonsense −50 %.
- `high_speed` = deviation at 70 % modulation (heating + speed term), only shown
  when heating is shown.
- Month closes in the first nightly job of the next month (23:01). `values` use
  overlapping windows, `month_only` does not and feeds `wear_status`.
- `brine_slope`: information only (attribute), NOT applied to the model. Decide
  after a winter and a summer with ≥ 3 K brine range.
- Minute log: UTC days, plain CSV until the day after, then gz. Store holds 400
  days of jumps, `jumps.csv` holds all. Never put these files in the repository.

## v0.5.8 additions

- **`MODEL_FORMULA`: raise it with every change of `model_elec_kw` or
  `brine_correction_k`.** The tracker compares `basis_key()` with the stored basis
  and rebuilds jumps and months from the minute log (420 days: 5 s, 80 MB).
- Minute columns after `cooling` are not used by the calibration. New columns: only
  append. A file may contain several header lines; the reader handles that.
- `Jump.near`: another change within 16 min. Marked, not rejected: rejecting cost
  40 % of the jumps and doubled the high-speed uncertainty for no gain.
- `coordinator._raw`: numbers of groups 1, 2, 10, 60 without an entity → diagnostics
  and minute log. 10/1/29050 very probably lifetime heat in kWh, 10/1/2081 operating
  hours, 60/254/22 probably pump speed. Confirm before showing them as entities.
  Texts and long values are never kept (names, serial numbers).
- DpId 8 (entity key `power_limit`, "%") is really the RETURN TEMPERATURE. Not
  renamed: the unit change would break existing statistics.
- `brine_monitor.py`: message only. Uses `last_reported`, not `last_changed`.
- Health index, known limits (not changed): fixed source temperature; the judged day
  is part of its own reference, so "high" is exceeded by 0.5 % of healthy days, not
  1 %; Hoval's electricity counter misses a roughly constant part while running. For a
  source correction use the brine INLET only: the outlet falls with a clogged filter
  and would hide it.
- The heat pump contains two more speed-controlled pumps (data sheet).

## COP (v0.5.5)

`coordinator.cop` = `const.model_heat_kw(mod, t_gen)` / `heat_pump_total_kw`.
`HEAT_*` = linear fit of DpId 29051 on fresh polls. Raw 29051 is unusable live
(15-min polls, holds after stops; averaging it over runs also reads low because
the first minutes carry the previous 0). `calculate_cop`, its `COP_*` constants
and `CONF_APPROACH_K` were removed. `MODEL_Q_*` is NOT the heat output, only a
shape term of the electrical fit. Tank balance: 29051 maybe 10–15 % optimistic.

### Entity subscriptions for COP-dependent sensors
| Sensor | Subscribes to |
|--------|--------------|
| HovalDynamicCOPSensor | MODEL_INPUT_DPIDS |
| HovalHeatPumpElecPowerSensor | MODEL_INPUT_DPIDS (v0.5.0) |
| HovalHeatPumpElecEnergySensor | MODEL_INPUT_DPIDS + 60 s committing tick |
| HovalBrinePumpPowerSensor | dp_20052, dp_20053, dp_30, cooling_signal |
| HovalHeatingPumpPowerSensor | dp_20052, dp_20053, dp_30, dp_2051, cooling_signal |
| HovalStandbyPowerSensor | connection_signal only (constant value) |
| HovalTotalElecPowerSensor | MODEL_INPUT_DPIDS, dp_2051, heater_signal, cooling_signal |
| HovalTotalElecEnergySensor | MODEL_INPUT_DPIDS, dp_2051, heater_signal, cooling_signal + 60 s committing tick |

---

## Electric heater detection (coordinator.electric_heater_on)

v0.5.1 rule — see the model section above. Returns None until status_ww, dhw
and dhw_sp have been received. Recomputed (with the latches) on every
MODEL_INPUT_DPIDS update. Rated power from `entry.options["heater_power_kw"]`
(default 3.0 kW — set it to the metered value).

---

## Pump/standby model (coordinator properties, v0.3.0)

```python
heat_pump_active  # bool|None: modulation > COMPRESSOR_RUNNING_MODULATION; None until dp_20052 seen
heating_pump_active  # v0.5.5: pumps_active OR heating demand (2051 == 1)
pumps_active      # bool|None: heat_pump_active OR passive_cooling_on; None only if BOTH unseen
brine_pump_kw     # options: CONF_BRINE_PUMP_POWER, default 30 W -> kW
heating_pump_kw   # options: CONF_HEATING_PUMP_POWER, default 20 W -> kW
standby_kw        # options: CONF_STANDBY_POWER, default 12 W -> kW (unconditional — never zero-filled)
```
Brine + heating pump share `pumps_active` because passive cooling circulates
the ground loop through the floor circuit with the compressor bypassed — both
pumps physically run in that mode too, not just during active heating/DHW.
This is why `cooling_power_kw` was retired from Total Electrical Power/Energy:
it modelled the same two pumps as one lump estimate; keeping both would
double-count during passive cooling.

---

## Health index (health.py, v0.3.2)

Daily self-referential FDD model. **Measured inputs only** — the synthetic
`calculate_cop()` is deliberately NOT an input (no measured electrical
quantity in it ⇒ any η built on it is circular; this was the flaw in the
original spec that v0.3.2 corrects).

```
CycleRate(day) = Δ dp2080                       (hardware cycles counter)
PF(day)        = ∫ dp29051 dt / (Δ dp23009 · 1000)   [kWh_th / kWh_el]
COP_carnot     = (flow°C+273.15)/(flow−t_source) per 5-min SH sample
η(day)         = PF / mean(COP_carnot)          ("Gütegrad", whole-unit)
T²             = z' Σ⁻¹ z  over trailing 90 qualifying days (min 30)
```

Two layers in `health.py`:
- `HealthModel` — pure Python, zero HA imports, fully serialisable
  (`to_dict`/`from_dict`), unit-tested standalone in `tests/test_health.py`.
  Owns: mode gate (`classify_mode` — DHW dp2052==8 wins > passive cooling
  dp2051==9 > SH needs modulation>1 & program not in
  HEALTH_EXCLUDED_PROGRAMS; unseen program never blocks), `_DayAccumulator`
  (left-Riemann thermal integration over compressor-running samples, gap cap
  HEALTH_MAX_GAP_S=900 s so restarts/outages never create energy, counter
  first/last endpoints + reset detection, flow-vs-heat-gen >3 °C ⇒ suspect),
  day qualification with explicit reject reasons, baseline → z → ridge-
  regularised 2×2 Σ → analytic T², statuses, sustained-alert run, YoY anchor,
  confidence metric.
- `HealthTracker` — HA glue: 5-min `async_track_time_interval` tick (no-op
  while disconnected), builds a `Sample` from the coordinator, own `Store`
  (`{DOMAIN}_{entry_id}_health`), debounced 30 s saves + final save on stop,
  dispatches `health_signal`. Created in `__init__.py` and attached as
  `coordinator.health_tracker` BEFORE the sensor platform is forwarded;
  stopped in `async_unload_entry` before the coordinator.

Cold-start protection (v0.3.3 — rationale in AUDIT_v0.3.3.md):
- `coordinator.is_restored(dp_id)` — True while a dp_id is still seeded from
  the Store and no live frame has arrived. Backed by the pre-existing
  `_restored_dpids` set (cleared per-dpid in `_update_dp`); the health
  sampler is its only consumer. `get_value()` deliberately cannot make this
  distinction — restored values exist so the derived power sensors resolve
  immediately after a restart.
- `Sample.blind` ⇒ `add_sample` integrates NOTHING (no thermal, no mode
  seconds, no Carnot, no counter endpoints) and charges the interval to
  `_DayAccumulator.unknown_s`. `Sample.elec_fresh` / `cycles_fresh` gate the
  two hardware-counter endpoints independently, since a stale endpoint
  corrupts Δ directly.
- Over-long intervals (> HEALTH_MAX_GAP_S) are also charged to `unknown_s`
  instead of being silently dropped — v0.3.2's gap cap prevented phantom
  *integration* but left the resulting numerator/denominator mismatch
  invisible. Negative steps (clock adjustments) are dropped and NOT charged.
- Day close rejects `stale_restore` when `unknown_s > HEALTH_MAX_UNKNOWN_S`
  (600 s). Bound derived from the 5 kWh qualifying minimum: keeping induced
  PF error under ~5 % means < 0.25 kWh unobserved ≈ 10 min at ~1.5 kW.
- Two tiers, because CAN broadcasts on change and a pure freshness gate
  deadlocks on a genuinely unchanging value: HEALTH_FRESH_REQUIRED
  (modulation, thermal power — no timeout, ever) vs HEALTH_SETTLE_REQUIRED
  (statuses, heat-gen temp — freshness OR HEALTH_SETTLE_S = 3600 s).
- Blindness at the START of a day is harmless and uncounted: endpoints and
  the thermal integral both begin at the first observed sample, so they stay
  mutually consistent.

Key statistical decisions (rationale in AUDIT_v0.3.2.md):
- "elevated" = empirical 95th percentile of the window's own T², with the
  trailing HEALTH_ALERT_RUN_DAYS excluded from the percentile pool
  (**self-masking guard** — a sustained fault must not lift its own
  threshold; found by test).
- "high" = parametric Hotelling limit, closed-form F(2, n−2) quantile:
  `f_quantile_df1_2(q,d) = (d/2)((1−q)^(−2/d) − 1)` — no SciPy. The naive
  empirical 99th percentile at n≈90 is meaningless (interpolates the top
  two order statistics).
- HEALTH_ETA_PLAUSIBLE = (0.08, 0.85): whole-unit PF ÷ WATER-side Carnot at
  this installation's ~13.5 K lift ⇒ healthy η ≈ 0.18; a 25 % degradation
  (≈0.13) must stay INSIDE the band to be flagged rather than rejected.
  Calibrated by the end-to-end simulation in tests/test_health.py. Do not
  "fix" it back to the literature's 0.4–0.6 (refrigerant-side reference).
- `eta_yoy_delta`: season-matched year-over-year mean-η delta (365-day
  offset, ±21-day tolerance, needs ≥30 prior-season days) — the
  NON-adaptive anchor; the rolling baseline alone tracks-and-hides slow
  drift. Note: the trailing-90-*qualifying*-day window straddles the summer
  gap at season start (mixes ~30 old-season days) — deliberate, gives
  autumn an immediate baseline.
- Confidence (Health Confidence sensor) = 100 × maturity(n/90) ×
  (0.30·resolution + 0.30·yield + 0.20·sensor_consistency +
  0.20·conditioning). Data certainty, NOT health level.

Entities (sensor.py): `HovalHealthIndexSensor` (T² + full attrs),
`HovalHealthStatusSensor` (ENUM: normal/elevated/high/insufficient_baseline/
insufficient_mode_data), `HovalHealthConfidenceSensor` (%). All push on
`health_signal`, available whenever the tracker exists (independent of the
TCP connection — they render stored statistics). Diagnostics gained a
"health" block (latest, confidence, last 14 day-records).

---

## Restart persistence (coordinator.py, v0.3.0)

```python
self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_state")
self._restored_dpids: set[int] = set()
```
- `async_start()` calls `_async_load_persisted()` **before** the read loop
  starts and **before** `__init__.py` forwards the sensor platform — seeds
  `self._data` from the store for every dp_id in `PERSISTENT_DPIDS`.
- `__init__.py` calls `coordinator.async_replay_restored_signals()`
  **after** `async_forward_entry_setups()` — fires `dp_signal` (+ `heater_signal`
  / `cooling_signal` as applicable) for each restored dp_id, now that entities
  are subscribed. This is the step that actually makes Total Electrical Power
  resolve to a real number immediately after a restart.
- `_update_dp()` schedules a debounced (`PERSIST_SAVE_DELAY_S` = 30 s) write
  via `Store.async_delay_save()` whenever a `PERSISTENT_DPIDS` member changes,
  and drops the dp_id from `_restored_dpids` (live data always wins).
- A corrupt/missing store logs a warning and returns — never blocks startup.


---

## Architecture

```
__init__.py      Setup; publishes the coordinator on entry.runtime_data
                 (v0.4.0, was hass.data); replays restored signals
                 post-platform-setup. NO options update listener — the
                 reload is owned by OptionsFlowWithReload (see below).
config_flow.py   ConfigFlow (IP+port, _abort_if_unique_id_configured with
                 reload_on_update=False);
                 OptionsFlowWithReload (heater, cooling [legacy],
                 source_temp, approach_k [v0.3.1], brine_pump, heating_pump,
                 standby)
coordinator.py   TCP reader; frame parser; signals; Store-backed restart
                 persistence (v0.3.0); cop / heater_power_kw / source_temp_c /
                 approach_k_c (v0.3.1) / brine_pump_kw / heating_pump_kw /
                 standby_kw / heat_pump_active / pumps_active properties;
                 v0.3.2 hot-path caches (_dp_signal memo, _BE_VLEN table)
health.py        v0.3.2 — HealthModel (pure statistics) + HealthTracker
                 (5-min sampler, own Store, health_signal)
sensor.py        HovalSensor, HovalPersistentSensor, HovalDynamicCOPSensor,
                 HovalHealthIndexSensor/StatusSensor/ConfidenceSensor (v0.3.2),
                 HovalElectricHeaterPowerSensor, HovalElectricHeaterEnergySensor,
                 HovalPassiveCoolingPowerSensor/EnergySensor (legacy, v0.3.0),
                 HovalHeatPumpElecPowerSensor, HovalHeatPumpElecEnergySensor,
                 HovalBrinePumpPowerSensor, HovalHeatingPumpPowerSensor (v0.3.0),
                 HovalStandbyPowerSensor (v0.3.0),
                 HovalTotalElecPowerSensor, HovalTotalElecEnergySensor
binary_sensor.py HovalElectricHeaterBinarySensor
const.py         All constants; calculate_cop(source_temp, approach_k;
                 blended regimes — v0.3.1); _cop_base_sh/_cop_base_dhw;
                 sensor descriptions; PERSISTENT_DPIDS (extended v0.3.0);
                 STORAGE_VERSION / PERSIST_SAVE_DELAY_S (v0.3.0)
strings.json / translations/en.json   Options UI (7 fields as of v0.3.1)
```

## Dispatcher signals
- `hoval_can_{entry_id}_dp_{dp_id}` — DatapointId update
- `hoval_can_{entry_id}_electric_heater` — heater on/off change
- `hoval_can_{entry_id}_cooling` — passive-cooling on/off change (also used
  as the recompute trigger for `pumps_active`-dependent sensors, v0.3.0)
- `hoval_can_{entry_id}_connection` — TCP connected/disconnected
- `hoval_can_{entry_id}_health` — health model updated (every processed
  5-min sample; entities re-render state + attributes) (v0.3.2)

---

## Known gaps / future work
1. **0x70 PUSH-MULTI** — compact status blocks not decoded (skipped by the
   length-aware parser via end-marker scanning; never corrupts monitored dpids)
2. **LIST text labels** — DpIds 3050/9075 show integer codes
3. ~~**COP_SOURCE_TEMP** not yet in options flow~~ — done in v0.3.0
   (`CONF_SOURCE_TEMP`, still a manual seasonal estimate — no CAN datapoint
   reports ground-loop temperature on this installation)
4. ~~**Winter heater capture**~~ — validated against metered boosts in v0.5.0/0.5.1
   (incl. boost + space-heating overlap)
5. **Write support** — 0x56 frames observed; format partially characterised
6. **Frame value-field offset** — the parser assumes the value sits at byte 10
   immediately before `FF 02` (per the documented layout). If the device ever
   emits trailing bytes before `FF 02`, the `framing_errors` counter rises and
   the data watchdog forces reconnects — i.e. the assumption is observable and
   fail-safe, not silent. Re-confirm against a live capture if `framing_errors`
   is non-trivial in the field.
7. **Brine pump wattage (30 W default, v0.3.0)** — Hoval's spec sheet confirms
   it's the same high-efficiency pump class as the heating-circuit pump, but
   the exact figure hasn't been independently measured on this installation;
   update `CONF_BRINE_PUMP_POWER` once confirmed.
8. ~~**Approach-k calibration**~~ — option removed in v0.5.5
9. **Stale-restore integration window** — restored (persisted) nonzero
   `current_heating_power`/`compressor_modulation` can integrate phantom
   compressor energy after a restart if the compressor stopped while HA was
   down (CAN broadcasts on change; the stop frame was missed and won't
   repeat). v0.3.1's 60-s committing tick does NOT close this — it re-reads
   the same coordinator values. Deliberately not addressed (owner decision:
   keep startup/persistence logic untouched); bounded by the stochastic CAN
   retransmit interval. If addressed later: gate the integrators' compressor
   term on a live-confirmed flag rather than changing replay.
10. **status_heat_pump (DpId 2053)** is now decoded and persisted but not yet
   consumed by any derived property — `passive_cooling_on` still reads
   `status_heating_circuit` alone. Combining both status codes (as the
   reference power-model script this was cross-checked against does) would be
   a more robust passive-cooling detection than the current single-status read.

## Tests
`python3 tests/run_all.py` runs all eight suites (one subprocess each, since
every suite installs its own `sys.modules` HA stubs). 713 checks (v0.5.8), exit 0 == pass.
Individually: `test_protocol`, `test_health`, `test_thread_safety`,
`test_config_flow`, `test_lifecycle`, `test_monthly`, `test_calibration`, `test_brine_monitor`. All standalone (stub HA, including a
functional in-memory `Store` stub); only `voluptuous` is required, for the
config-flow suite.

### Invariants the v0.4.0 suites lock down

**Dispatcher targets must be `@callback` (test_thread_safety).** HA infers a
job type per dispatcher target: a coroutine is awaited, a `@callback` runs
inline on the loop, and *anything else* becomes an executor job on a worker
thread. A bare `lambda: self.async_write_ha_state()` therefore wrote entity
state off-loop and raised `RuntimeError` on HA 2026.9. Never pass an
undecorated callable to `async_dispatcher_connect`. Note the old
`callback=lambda f: f` stub in test_protocol cannot detect this — the
thread-safety suite installs a faithful stub that sets the real marker.

**No config-entry update listener (test_config_flow).** Combining
`add_update_listener` with a reloading config-flow helper is an error from
HA 2026.12. `OptionsFlowWithReload` plus `reload_on_update=False` replaces it;
both halves are required. These are AST-asserted so they cannot regress.

**No runtime state in `hass.data` (test_config_flow, test_lifecycle).**
Use `entry.runtime_data`. Read it as `getattr(entry, "runtime_data", None)`
in diagnostics — the attribute is absent, not `None`, on an unloaded entry.

**Unload must leak nothing (test_lifecycle).** Five consecutive setup/unload
cycles assert zero surviving timers and zero live background tasks.

test_health.py cold-start group (v0.3.3) reproduces the defect end-to-end:
the same simulated restart day run with and without the fix, asserting the
pre-fix path integrates > 3 kWh of phantom heat and qualifies silently while
the fixed path rejects with `stale_restore`. test_protocol.py gained a
tracker-level gate test driving a REAL coordinator with a populated
`_restored_dpids`, covering both tiers.

test_health.py (v0.3.2) covers: the closed-form F(2,d) quantile (converges
to χ²₂/2), the mode gate, day aggregation (thermal integration, Carnot
cross-check, gap capping), every qualification/rejection path, baseline →
T² → status incl. the ridge path and the self-masking percentile guard, a
45-day end-to-end simulation through 5-min samples with a 1 kWh-quantised
electrical counter plus an injected degradation, the YoY anchor, confidence
monotonicity, and the to_dict/from_dict round-trip. test_protocol.py gained
a health-tracker glue group (tick→sample→store→signal, disconnected no-op,
tracker restart round-trip).
Covers COP points (v0.3.1: anchor k-invariance, k=0 legacy equivalence,
blend continuity/monotonicity, defaults src=16.5/k=7, guard/clamp edges),
numeric decode, adversarial framing, watchdog, integrators incl. the
v0.3.1 re-sampling group (COP change mid-plateau, committing tick,
disconnect guard, no-arm-from-nothing), option parsing for all 7 fields
(incl. approach_k default/override/garbage/clamps) and `pumps_active`
transitions, and a full persistence round-trip (save → simulated restart →
load → signal replay → live-data overwrite → corrupt-store fallback).
