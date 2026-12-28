# Hoval CAN — Home Assistant Integration

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)
![Version](https://img.shields.io/badge/version-0.5.8-blue)
![HA min version](https://img.shields.io/badge/HA-2026.11%2B-green)
![Tests](https://img.shields.io/badge/tests-531%20checks-brightgreen)

Local-push integration for Hoval heat pump systems with the **WLAN Gateway**. Connects to the proprietary CAN-BUS TCP stream on port 3113. No cloud, no Modbus module required. Strictly **read-only** — nothing is ever written to the bus.

---

## Installation

### Via HACS
1. HACS → **Integrations** → ⋮ → **Custom repositories**
2. URL: `https://github.com/GMH224/hoval_can` — category **Integration**
3. Download, restart HA

### Manual
Copy `custom_components/hoval_can/` to your HA `custom_components/` directory, restart.

---

## Setup

**Settings → Devices & Services → Add Integration → Hoval CAN**

Enter the gateway IP address. Port defaults to 3113. HA tests the connection before saving.

### Options (Configure button)

**Settings → Devices & Services → Hoval CAN → Configure**. Two pages; everything
is saved at the end of page 2.

**Page 1: power values**

| Option | Default | Range | Notes |
|---|---|---|---|
| **Electric Heater Rated Power** | 3.0 kW | 0.5–12.0 kW | Check unit data plate |
| **Passive Cooling Power** | 100 W | 0–500 W | Legacy — kept for its own entity's history; **no longer** part of Total Electrical Power/Energy (see below) |
| **Model Source Temperature** | 16.5 °C | −5–25 °C | Tuning value of the electrical model, **not** a thermometer reading: it was fitted together with the other model constants. Leave it at 16.5 °C; entering the real brine temperature makes the power read too high. Also the constant source input of the health index |
| **Brine/Source Pump Power** | 30 W | 0–200 W | Ground-loop circulation pump. Same class of high-efficiency pump as the heating-circuit pump per Hoval's spec sheet — **estimate**, confirm against the actual pump if you can |
| **Heating Circuit Pump Power** | 20 W | 0–100 W | Nameplate dynamic range 4–40 W. *(v0.5.5)* also counted between compressor runs while the circuit has heating demand |
| **Standby Power** | 12 W | 0–100 W | TopTronic E controller + 3-way valve actuator idle draw. Always added, independent of heat pump/DHW/cooling state |

**Page 2: sensors and calibration** — all optional

| Option | Default | Range | Notes |
|---|---|---|---|
| **Brine inlet temperature sensor** | *(empty)* | any temperature sensor | *(v0.5.5, optional)* Home Assistant sensor on the line coming **from** the borehole. Brine colder than 11.5 °C while running raises the calculated power (≈ 2.4 % per °C) and lowers the COP. See *Brine temperature sensor* |
| **Brine outlet temperature sensor** | *(empty)* | any temperature sensor | *(v0.5.6, optional)* Sensor on the line going **back** to the borehole. Only used for the monthly brine figures |
| **House consumption sensor** | *(empty)* | any sensor in W or kW | *(v0.5.7)* Power of the **whole house** including the heat pump, whether it comes from the grid, solar panels or battery. Not the grid meter alone. Switches the calibration on. See *Calibration against the house meter* |
| **Solar power sensor** | *(empty)* | any sensor in W or kW | *(v0.5.7)* All panels together. Only used to skip measurements in strong sun |
| **Keep a minute log** | on | on / off | *(v0.5.7)* 13 months of measured values in the configuration folder. Only with a house consumption sensor |
| **Automatic correction** | **off** | on / off | *(v0.5.7)* Off: deviations are only shown |

COP is **not** configurable — it follows from the electrical model (see below).

---

## Entities

### Sensors (59, plus 5 with a house consumption sensor and 1 with a brine outlet sensor)

#### Temperatures (7)
`outdoor_temp`, `room_temp`, `flow_temp`, `dhw_temp`, `heat_gen_temp`, `solar_storage_temp`\*, `circulation_temp`\*

\* Disabled by default.

#### Thermal Power & Performance (5)
`heat_pump_power` (%), `power_limit` (%), `compressor_modulation` (%), `current_heating_power` (kW), `wez_switch_cycles`

#### Dynamic COP (1) — new in v0.2.1
| Entity | Notes |
|---|---|
| `sensor.hoval_can_heat_pump_cop` | Live calculated COP; 0.0 when not running |

#### Electrical Power & Energy (11) — extended in v0.3.0
| Entity | Unit | Persists |
|---|---|---|
| `sensor.hoval_can_heat_pump_electrical_power` | kW | — |
| `sensor.hoval_can_heat_pump_electrical_energy` | kWh | ✅ |
| `sensor.hoval_can_electric_heater_power` | kW | — |
| `sensor.hoval_can_electric_heater_energy` | kWh | ✅ |
| `sensor.hoval_can_passive_cooling_power` | kW | — (legacy — no longer part of Total, see below) |
| `sensor.hoval_can_passive_cooling_energy` | kWh | ✅ (legacy — no longer part of Total, see below) |
| `sensor.hoval_can_brine_pump_power` | kW | — |
| `sensor.hoval_can_heating_pump_power` | kW | — |
| `sensor.hoval_can_standby_power` | kW | — |
| `sensor.hoval_can_total_electrical_power` | kW | — |
| `sensor.hoval_can_total_electrical_energy` | kWh | ✅ |

#### Hardware Counter (1)
`sensor.hoval_can_total_wez_electrical_energy` (MWh, from device — persistent)

#### Health Index (3) — new in v0.3.2
| Entity | Unit | Notes |
|---|---|---|
| `sensor.hoval_can_health_index_t2` | — | Hotelling-T² statistic for the latest qualifying day; model internals (z-scores, PF, Gütegrad η, baseline stats, limits, YoY drift) exposed as attributes |
| `sensor.hoval_can_health_status` | enum | `normal` / `elevated` / `high` / `insufficient_baseline` / `insufficient_mode_data` |
| `sensor.hoval_can_health_confidence` | % | Certainty of the health **data** (0–100 %) — *not* a health level. Component breakdown in attributes |

See **Heat Pump Health Index** below for methodology and expected behaviour.

#### Status, Setpoints, Modes, Firmware extensions
See entity registry after installation.

### Binary Sensor
`binary_sensor.hoval_can_electric_heater_active` — True when Heizstab is running.

---

## COP

`sensor.hoval_can_heat_pump_cop` *(redefined in v0.5.5, same entity)*:

```
COP  = heat output / total heat-pump power (compressor + both pumps)
heat = 6.27 + 0.166 × (modulation − 30) − 0.053 × (T_gen − 35)   [kW]
```

- The power is exactly the value behind the electrical power sensors, so COP and
  electricity can no longer disagree.
- The heat line is a fit of the heat output the unit itself reports
  (`current_heating_power`, DpId 29051). The raw value is not used directly
  because it is polled only every ~15 min and keeps its last value after a stop.
- 0.0 while the compressor is off, Unknown until on/off and the heat-generator
  temperature are known.
- The reported heat output is Hoval's own estimate. A rough storage-tank heat
  balance on five boost charges came out about 10–15 % lower (tank losses not
  included), so the true COP may be somewhat below the displayed one.

Up to v0.5.4 the sensor showed an older stand-alone formula that read about
15–20 % high in space heating. Expect a step down in its history.

---

## Monthly figures *(v0.5.6)*

Seven sensors, one value per calendar month:

| Sensor | Definition |
|---|---|
| Monthly Brine In / Out | Mean while the compressor runs, after its first 10 minutes |
| Monthly Brine Difference | Same, only at ≤ 35 % compressor speed so that months are comparable |
| Monthly COP Heating / Hot Water | Heat ÷ electricity of the heat pump incl. pumps |
| Monthly COP Total Without Electric Heater | Both together |
| Monthly COP Total With Electric Heater | Plus electric heater, standby and the heating pump between runs |

- **One stored value per month, dated in that month.** The month closes at
  midnight; its value is written to Home Assistant's long-term statistics
  (`hoval_can:monthly_*`) with the time stamp of the month's last hour, so
  January's value appears in January. If Home Assistant is off at midnight, the
  value is added at the next start with the same time stamp. Long-term statistics
  are not purged. Chart them with a *Statistics graph* card, period *Month*.
- **The sensor shows the last completed month**; attributes carry the month, the
  current month so far (refreshed daily) and the `statistic_id`.
- **Unknown instead of a doubtful value**, and no point in the chart: fewer than
  20 days observed, under 5 h of settled brine readings, or under 5 kWh for a COP.
- COP is total heat ÷ total electricity, not a mean of COP readings. Passive
  cooling electricity is left out.
- The COP figures come from the electrical model: they show operating conditions,
  **not wear**. Only the brine figures are measured. None of them feeds the
  health index.

**Last Calibration** (`date`): a note for yourself when you last compared the
integration with an electricity meter. Not used in any calculation. A comparison
once or twice a year is what can reveal a slow loss of compressor efficiency: the
measured power then drifts above the calculated one.

---

## Calibration against the house meter *(optional, v0.5.7)*

With a house consumption sensor the integration compares its calculated power
with reality, by itself, every night. **By default it only watches: power, energy
and COP do not change.**

### How it works

When the compressor starts, stops or changes speed, the house load jumps within
minutes. Each measured jump is compared with the calculated one; the slowly
changing rest of the house cancels out. A jump in a quiet house counts a lot, one
during cooking little, and about one jump in four is expected to be disturbed.
Left out: electric heater, passive cooling, missing meter values, restarts, and
solar power of 2 kW or more.

| Sensor | Meaning |
|---|---|
| Monthly Deviation Heating / High Speed / Hot Water | House meter minus calculation in %, last completed month. **Positive = the heat pump used more than calculated.** Heating and high speed use the last 60 days, hot water 180 days |
| Calibration Jumps This Month | Usable jumps; attributes say what was left out and why |
| Wear Status | `learning`, `normal`, `watch`, `check` |

- **Unknown instead of a doubtful value:** at least 60 jumps for heating, 20 each
  for high speed (70 % compressor speed) and hot water, on at least 10 different
  days, and an estimated uncertainty below 1 % (hot water 1.5 %).
- The attribute `preliminary` shows the present estimate after a few days, with
  its uncertainty. It is refreshed at 23:01.
- One stored value per month in the long-term statistics
  (`hoval_can:monthly_deviation_*`), like the other monthly figures.
- The **heating pump** wattage matters here: it runs between compressor runs and
  is part of every jump. 10 W wrong shifts the heating result by almost 1 %. Many
  pumps show their present power in watts on the display.

### Automatic correction

Leave it off until the deviations have been checked over a winter. When on, once
a month: at most 1 percentage point per change, at most ±5 % in total (high speed
±8 %), only with enough reliable data, and only if the new value also predicts
days it was not calculated from better than the old one. Past values are never
changed. Switching it off removes the correction at once.

### Wear

Drift is always measured against the original, uncorrected model, so the
correction cannot hide it. The brine temperature is taken into account. The
status stays on `learning` for 15 complete months; a sudden deviation above 5 %
is reported as a notification as soon as three earlier complete months exist. The
limits come from a simulation, not from a real worn compressor: treat the status
as a hint.

### Changing settings or updating *(v0.5.8)*

Every result belongs to a basis: formula version, source temperature, heating
pump power and the sensors in use. When it changes, everything still covered by
the minute log is recalculated in the background within seconds. Older months are
kept, but the wear check no longer mixes them in. An automatic correction starts
again from zero.

A sudden change stays in the attribute `sudden_changes` of the wear status for
good, even if the status itself calms down later.

### Files

`<config>/hoval_can_log/<entry id>/`: one compressed file per finished day (about
10 kB, 4 MB a year, deleted after 13 months) and `jumps.csv` (kept; `jumps_until_*.csv` after a recalculation). They contain
the load profile of your house: **never publish them.** They are part of Home
Assistant backups. The folder can be deleted at any time.

---

## Brine monitor *(optional, v0.5.8)*

With a brine **outlet** sensor, the entity **Brine Monitor** watches the brine
leaving the heat pump while the compressor runs:

| State | Condition |
|---|---|
| `watch` | below 5 °C for 5 minutes |
| `check` | below 4 °C for 3 minutes, replaces `watch` |
| `normal` | again after 10 minutes above 6 °C |
| unknown | no valid reading for an hour. Never shown as normal |

One notification per episode and level. Attributes: present value, lowest value
while running, last episodes.

> **This is a message, not a protection.** The integration only listens and cannot
> stop the heat pump. The limits are the author's choice, not Hoval's, and make
> sense for circuits filled with water. With antifreeze, lower values are normal.

---

## Brine temperature sensor *(optional, v0.5.5)*

The bus carries no brine temperature. If you have your own sensor on the line
coming from the borehole, select it under **Configure**.

- **It corrects, it does not replace.** Model source temperature = 16.5 °C +
  min(0, brine − 11.5 °C), limited to −8 K. 11.5 °C is the running brine inlet at
  which the model was calibrated.
- **Only colder brine acts.** With warmer brine (autumn, ~13 °C) the model
  already matched the meter without correction.
- **Only settled readings count:** taken after 10 minutes of compressor
  operation. At rest a pipe probe drifts toward room temperature.
- **On failure** (unavailable, no report for an hour, outside −10…30 °C) the last
  settled value is kept for 24 h, then the correction is dropped.
- Attributes of *Heat Pump Electrical Power*: `brine_used_c`,
  `brine_correction_k`, `total_without_brine_correction_kw`.
- Not used for the health index or passive cooling.

The size of the correction follows from the model's physics and has not yet been
confirmed against a meter with cold brine.

---

## Electrical Energy Calculation

### Heat pump (compressor)
```
Q     = 7.1 + 0.186 × (modulation − 30)                      [kW, model heat]
lift  = max(0, T_gen − T_source) + 22.3 + 0.70 × (Q − 7.1)   [K]
total = Q × lift / (0.772 × (T_gen + 273.15))                [kW, incl. pumps]
compressor = total − brine pump − heating pump options
```
Calibrated against a reference electricity meter. `T_source` is the model source
temperature option plus the optional brine correction. Energy is a left Riemann
sum, re-sampled on every model input and at least once a minute.

### Electric heater
```
elec_power  = heater_rated_kW   (when heater active)
elec_energy += elec_power × elapsed_hours
```

### Brine pump / Heating pump (new in v0.3.0)
```
pumps_active        = heat_pump_active OR passive_cooling_on
heating_pump_active = pumps_active OR heating circuit status == 1   (v0.5.5)
elec_power    = brine_pump_kw (pumps_active) + heating_pump_kw (heating_pump_active)
elec_energy  += elec_power × elapsed_hours
```
Since v0.5.5 the heating pump also counts between compressor runs while the circuit has heating demand (metered step about 40 W). Otherwise both pumps share the same trigger: they run whenever the compressor is drawing (heating/DHW) *or* the heating circuit is in passive/free cooling, since passive cooling circulates the ground loop through the floor circuit with the compressor bypassed.

### Standby (new in v0.3.0)
```
elec_power = standby_kw   (always, whenever the gateway is connected)
```
Not zero-filled like the other terms — this is the one component that's always a real number, so Total Electrical Power never sits at an artificial 0 during idle periods.

### Total
Independent counter — not a runtime sum of sub-sensors. As of v0.3.0:
```
total = heat_pump_elec + heater_elec + brine_pump_elec + heating_pump_elec + standby_elec
```
Passive Cooling Power/Energy (the pre-v0.3.0 lump estimate) is **no longer** part of this sum — it modelled the same physical pumps that Brine Pump Power + Heating Pump Power now cover individually; keeping both would double-count. The Passive Cooling entities themselves are unchanged and still update, purely so their own history isn't lost.

### HA Energy Dashboard
Add individually under **Settings → Energy → Individual devices**:
- `sensor.hoval_can_heat_pump_electrical_energy`
- `sensor.hoval_can_electric_heater_energy`
- `sensor.hoval_can_total_electrical_energy`

`sensor.hoval_can_total_electrical_energy` keeps the same `unique_id`/`entity_id` across the v0.3.0 upgrade — no dashboard changes needed, the counter just accrues a bit faster going forward (extra standby + pump load that wasn't tracked before).

---

## Heat Pump Health Index — new in v0.3.2

A daily, self-referential statistical health model for the compressor and
refrigerant circuit. There are **no absolute thresholds** anywhere in it —
Hoval publishes no field-level health limits for this unit, so the only
honest reference is the machine's own history.

### The two features (measured only)

| Feature | Source | What it catches |
|---|---|---|
| **CycleRate(day)** = Δ `wez_switch_cycles` (DpId 2080) | hardware counter | Short-cycling: control instability, load mismatch, refrigerant/valve faults. Wear-relevant even when the energy penalty is small |
| **Gütegrad η(day)** = PF(day) / mean COP_carnot(day) | measured | Efficiency degradation: fouled exchangers, refrigerant loss, compressor wear |

where **PF(day)** = ∫ Current Heating Power (DpId 29051) dt ÷ Δ Total WEZ
Electrical Energy (hardware counter DpId 23009, 1 kWh resolution), and
**COP_carnot** = T_flow[K] / (T_flow − T_source) per 5-minute space-heating
sample (flow temperature DpId 2, cross-checked against the heat-generator
temperature DpId 7 — divergence > 3 °C marks the sample sensor-suspect).

> **Why the live "Heat Pump COP" sensor is *not* an input:** that entity is a
> *model* of modulation and temperatures — it contains no measured electrical
> quantity. A health index built on it would divide one temperature model by
> another and could never move when the machine actually degrades. The health
> model deliberately uses only hardware counters and measured temperatures.

> **Why η ≈ 0.2 and not the textbook 0.4–0.6:** literature Gütegrad values
> reference the refrigerant-side lift. This η divides a *whole-unit* daily PF
> (pumps + standby are inside Δ23009) by the pure *water-side* Carnot COP —
> which at this installation's small floor-heating lift (~13.5 K →
> COP_carnot ≈ 22) yields healthy values near 0.18. Only the *relative*
> position vs. the unit's own baseline matters.

### Day qualification ("purity days")

DpId 2080 counts starts of the whole heat generator without a mode tag, so
cycles are attributed by using only days that are almost purely space
heating. A day enters the baseline only if **all** hold: ≥ 12 h of observed
telemetry; **< 10 min of mid-day unobserved time** (restart blindness or
sample gaps — see below); ≥ 2 h SPACE_HEATING_ACTIVE; DHW + passive-cooling share < 5 %
(real status datapoints: DpId 2052 == 8, DpId 2051 == 9); electric heater
never detected; Δ23009 ≥ 5 kWh (1 kWh counter quantisation); both counters
monotone; ≥ 6 valid Carnot samples with < 50 % sensor-suspect; η inside the
plausibility band (0.08–0.85). Rejected days are recorded with their reasons
(visible on the Health Status attributes and in diagnostics) — never fudged.

### Restarts and cold start (v0.3.3)

After a Home Assistant restart the integration seeds several datapoints from
its own store so the power sensors resolve immediately — but the CAN bus
broadcasts on change, so a datapoint can carry a *pre-restart* value for
many minutes until the device next sends it. Those seeded values are
indistinguishable from live ones to an ordinary sensor read.

For a model that **integrates over time** this matters: a stale
"compressor at 40 %, 3.5 kW" snapshot would fabricate heat that was never
produced, while Δ23009 and Δ2080 are device-side counters that advanced
regardless of whether HA was listening. The result is a corrupted η paired
with a *correct* cycle rate — exactly the decoupled pattern the T² fusion
reads as a fault.

The health sampler therefore asks the coordinator which datapoints are
still store-seeded and refuses to integrate those intervals at all. They
are recorded as **unobserved time** rather than silently dropped, because
the counters kept running: if more than 10 minutes of a day is unobserved,
Δ23009 includes energy the thermal integral cannot, so the day is rejected
with reason `stale_restore` instead of entering the baseline understated.
The same accounting catches plain outages and any sample gap over 15 min.

Modulation and thermal power must always be live (they drive mode
classification and the thermal integral); the status/temperature gates fall
back to their seeded values after a one-hour settle window, since a
broadcast-on-change bus never re-sends a value that genuinely has not
changed. Blindness at the *start* of a day is harmless and not counted —
the counter endpoints and the thermal integral then both begin at the first
observed sample.

### Fusion and statuses

Each qualifying day's (CycleRate, η) is standardised against the trailing
**90 qualifying days** (minimum 30) and fused with **Hotelling's T²** using
the baseline's own 2×2 covariance (ridge-regularised if near-singular — the
two features are physically correlated). Statuses:

- **normal** — T² at or below the baseline's empirical 95th percentile. The
  percentile pool excludes the trailing 5 days being judged, so a genuine
  sustained fault cannot raise its own alarm threshold.
- **elevated** — above the 95th percentile. `sustained_alert` goes true after
  ≥ 5 *consecutive* elevated days (single spikes are cold snaps, not faults).
- **high** — above the parametric Hotelling-T² control limit (closed-form
  F(2, n−2) quantile at 99 %).
- **insufficient_baseline** — fewer than 30 qualifying days yet.
- **insufficient_mode_data** — no qualifying day in 14 days (summer).

The rolling baseline adapts weekly, which also means it *tracks* slow
degradation — so the index additionally exposes **`eta_yoy_delta`**: the
current mean η minus the same season's mean one year earlier. That is the
deliberately non-adaptive anchor that makes multi-month drift visible.

### Health Confidence (the companion sensor)

`sensor.hoval_can_health_confidence` answers a different question: **how much
should you trust the index itself?** A health sensor showing white noise is
worthless — this sensor makes that visible instead of hiding it.

`confidence = 100 × maturity × (0.30·resolution + 0.30·yield + 0.20·sensor + 0.20·conditioning)`

| Component | Meaning |
|---|---|
| `maturity` | qualifying-day count vs. the full 90-day window — hard gate |
| `resolution` | median daily Δ23009 vs. the 1 kWh counter quantisation (full score at ≥ 20 kWh/day) |
| `yield` | fraction of the last 14 closed days that qualified |
| `sensor_consistency` | 1 − mean sensor-suspect fraction |
| `conditioning` | numerical stability of Σ⁻¹ (penalised once |ρ| > 0.9) |

Read them together: a T² excursion at 25 % confidence is a data problem
until proven otherwise; the same excursion at 85 % confidence deserves a
look at the machine.

### What to expect on this installation

Installed mid-summer, the status will read `insufficient_mode_data` /
`insufficient_baseline` until the heating season delivers ~30 qualifying
days — **the first real index is expected around November**, with confidence
rising toward its ceiling as the 90-day window fills over the winter. All
state survives restarts (own Store, debounced writes); connection outages
are never integrated into a day's energy or time.

---

## Electric Heater Detection

The Heizstab has no direct CAN-BUS datapoint. As of v0.5.1 it is detected as ON when:

1. DHW Status == 8 (DHW charging active)
2. DHW Setpoint ≥ 55 °C — only a boost/legionella charge (e.g. 62 °C) targets
   beyond what the heat pump can reach; normal charges never use the heater
3. DHW Temperature < DHW Setpoint
4. The compressor has **handed over**: it ran for the tank in this charge and
   then stopped (after a restart mid-charge: tank ≥ 50 °C)
5. The compressor is **not charging the tank** right now — it may be running
   for space heating at the same time

**What a boost looks like on the bus:** the compressor charges the tank to
~52 °C and stops; the heater finishes to the setpoint. During the heating season
the controller restarts the compressor for the house meanwhile (heat-generator
temperature ~28–35 °C, DHW status still 8), so heater and compressor run
together. Which job the compressor is doing is decided by the heat-generator
temperature (≥ 44 °C ⇒ tank), because the DHW status lags the real switch by
up to ~10 min. Verified against metered boost charges.

---

## Auxiliary Loads (Brine Pump, Heating Pump, Standby) — new in v0.3.0

Beyond the compressor and the DHW heater, three more always-relevant loads are now modelled, each configurable in Options:

| Load | Entity | Trigger | Default |
|---|---|---|---|
| Ground-loop (brine/source) pump | `sensor.hoval_can_brine_pump_power` | Compressor active **or** passive cooling active | 30 W |
| Heating-circuit pump | `sensor.hoval_can_heating_pump_power` | As brine pump, plus heating demand between compressor runs *(v0.5.5)* | 20 W |
| Standby (controller + valve actuator) | `sensor.hoval_can_standby_power` | Always, whenever connected | 12 W |

Both pumps run in passive cooling because passive ("free") cooling circulates the ground loop through the floor circuit with the compressor bypassed — both pumps physically run in that mode, not just during active heating/DHW. This is why the older single `cooling_power_kw` estimate was retired from the Total calculation: it modelled the same two pumps as one lump figure, and keeping it alongside the new per-pump terms would double-count.

The brine pump's default (30 W) is an estimate — Hoval's own spec sheet confirms it's the same class of speed-regulated high-efficiency circulator as the heating-circuit pump (not a separate high-draw unit), but the exact wattage hasn't been independently measured on this installation. Update the option once you've confirmed it against the actual pump.

---

## Restart Persistence — new in v0.3.0

CAN only re-broadcasts a datapoint when its value changes, which is a problem for Total Electrical Power specifically: if HA restarts while, say, the Heat Pump Status hasn't changed in hours, that datapoint might not arrive again for a long time — leaving the derived power sensors sitting at Unknown in the interim, which breaks the Energy dashboard's long-term statistics for that gap.

To close this, the coordinator now persists the last-known value of the datapoints that feed `cop`, `electric_heater_on`, `passive_cooling_on`, and `heat_pump_active`/`pumps_active` (`status_heat_pump`, `status_heating_circuit`, `status_dhw`, `compressor_modulation`, `heat_gen_temp`, `current_heating_power`, `dhw_temp`, `dhw_setpoint`) using Home Assistant's `Store` helper, debounced to one write per 30 s. On restart, this is loaded *before* the sensor platform is even set up, and replayed as dispatcher signals once entities are subscribed — so Total Electrical Power resolves to a real number immediately after a restart instead of waiting for the next CAN broadcast.

Live CAN data always overwrites a restored value the moment it arrives. A corrupt or missing store degrades gracefully to a cold start (today's pre-v0.3.0 behaviour) rather than blocking the integration from loading.

---

## Changelog

### v0.5.8 — Data for a better health index, brine monitor

Power, energy, COP and all existing entities are unchanged.

- **Minute log:** supply, return, heat value with age, tank, starts, status values,
  lifetime counters and probably the pump speed. Needed for a better health index.
- **Recalculation** after an update or a change of settings, so neither looks like
  wear.
- **Brine Monitor** (new entity, only with a brine outlet sensor).
- **Sudden changes** are kept permanently. Jumps close to another change are marked.
- **Health index:** an operating state that was never received counts as unobserved
  instead of idle or heating.
- **Diagnostics:** lists received values without an entity; the address is now also
  removed from the title and from error messages.

### v0.5.7 — Calibration against the house meter (watch mode)

Existing entities, power and COP values are unchanged. Without a house
consumption sensor nothing new runs.

- **Nightly comparison** with a house consumption sensor, five new sensors:
  three monthly deviations, usable jumps, wear status.
- **Configure has two pages.** The brine sensors moved to page 2; the selection
  is kept.
- **Minute log** for 13 months in the configuration folder.
- **Automatic correction** in small, limited steps. Off by default.

### v0.5.6 — Monthly figures and calibration date

Existing entities, power and COP values are unchanged.

- **Seven monthly sensors** for brine and COP, one permanently stored value per
  month, dated in the month it describes.
- **Optional brine outlet sensor** (Configure), used only for the monthly figures.
- **Last Calibration** date entity.


### v0.5.5 — Winter calibration, consistent COP, optional brine sensor

Entity IDs, units and history unchanged. Requires Home Assistant 2026.11+.

- **Power +3 %.** 189 metered compressor runs (Sep–Dec, 30–80 % modulation):
  v0.5.4 read 1–3 % low in space heating in every period; now 0…+2 %. Hot-water
  charges −6 % → −4 % (8 runs). The "~6 % low" noted for v0.5.4 was mostly an
  artefact of the baseline used in that analysis.
- **COP from the electrical model.** Heat output / total power instead of the old
  stand-alone formula, which read 15–20 % high in space heating. The displayed
  value steps down.
- **Heating pump counted between compressor runs** while the circuit has heating
  demand (~0.2 kWh/day on the reference installation).
- **Optional brine inlet sensor** (Configure): colder brine raises power and lowers
  COP. Empty = no change.
- The option *COP Approach Temperature k* is gone (it only fed the old COP formula);
  a stored value is ignored. *Ground-Loop Source Temperature* is now labelled
  *Model Source Temperature* — same setting, keep your value.

### v0.5.4 — Live compressor modulation (DpId 30)

Entity IDs, units, options and the model parameters unchanged.

- **On/off and modulation from DpId 30.** "Heat Pump Power" (DpId 30) is the
  live compressor modulation, polled every few seconds; it matched every
  polled modulation within ±2 % and the meter's start/stop steps. Since the
  gateway stopped polling the operating message, v0.5.3 followed the
  compressor ~9 min late at start and stop and used modulation up to 30 min
  old. v0.5.4 uses DpId 30 while fresh (≤ 5 min): wrong on/off minutes in a
  10-day replay 846 → 124 (rest is replay grid alignment), run-to-run error
  spread −17 … +17 % → −10 … +3 %. Falls back to the v0.5.3 logic if DpId 30
  goes silent.
- Cold space-heating runs with a generator above 44 °C no longer use the
  hot-water modulation curve when the live value is available.
- New diagnostic `model_modulation`; `onoff_source` can read
  `heat_pump_power`. The stale-operating-message warning is suppressed while
  DpId 30 is fresh.
- Known: the model reads ~6 % low in cold weather (colder brine than the
  configured 16.5 °C) — recalibration with measured brine temperatures.

### v0.5.3 — On/off from fresh evidence only (silent datapoints)

Fixes the "0 kW while the compressor runs" seen with v0.5.1 and v0.5.2. Entity
IDs, units and options unchanged; passive cooling unchanged.

- **Root cause:** the gateway decides which datapoints it polls, and a
  setpoint change in the vendor app changed that set. The WEZ operating
  message (DpId 20053, the on/off source since v0.5.0) then kept its last
  value — 0 — for hours while the compressor ran. Home Assistant history only
  records changes, so a value that stops arriving looks like a constant one.
  v0.5.2's override could not act after the upgrade restart because it waited
  for a live 20053 frame that never came.
- **Fixed:** the integration now records when every datapoint was last
  *received*. 20053 is trusted only while fresh (≤ 5 min; normally every
  75 s). When it goes silent, on/off follows the compressor modulation (20052)
  while that is fresh (≤ 20 min). Nothing fresh → off. A restored value is
  never evidence of a running compressor (20053 gets a 5-min grace after
  start-up). Replay of the field event: v0.5.1 0 kWh, v0.5.2 after a restart
  0.5 kWh, v0.5.3 2.2–2.8 kWh (meter 2.7 kWh). No change anywhere else in six
  weeks of data.
- **New:** attribute `onoff_source` on *Heat Pump Electrical Power*
  (`operating_message`, `modulation_override`, `modulation`, `stale`), input
  ages in diagnostics, and a log warning when 20053 has not arrived for 10 min.
- **Improved:** at the start of a space-heating run, before the first
  modulation poll, the model uses the previous run's first polled modulation
  instead of 30 % (those minutes: −19 % → −7 %). Space heating overall
  −6.4 % → −5.1 % and −10.1 % → −8.8 % (whole-run energy, two periods).
- **Fixed:** *Heat Pump Power* (DpId 30) and *Operating Status* (DpId 34)
  showed "Unknown": their frames come from a group the parser dropped. They
  now decode (meaning still to be confirmed).
- Known, unchanged: remaining calibration bias (space heating −5 … −9 %,
  normal DHW charges ~−15 %) — December recalibration with measured brine.

### v0.5.2 — Stuck operating message, load-dependent COP

Replayed minute-by-minute through this code against a reference electricity
meter (six exports, about six weeks, restarts emulated). Entity IDs, units and
options unchanged; passive cooling unchanged.

- **Fixed: a whole run counted as 0 kW when the operating message got stuck.**
  DpId 20053 can stay at 0 while the compressor runs (seen once: 96 min,
  probably while the Hoval app and the unit display were both in use). Fresh
  modulation frames now override a stuck 0, but only ≥ 3 min after a live
  stop, so the stale modulation value right after a normal stop never counts;
  a modulation frame of 0 ends it. Never active after a restart or reconnect
  until a live 20053 frame has been seen. Metered interval: v0.5.1 0 kWh,
  v0.5.2 2.55 kWh (meter 2.61). No false overrides in the rest of the data.
  New diagnostic `opmsg_overridden` (diagnostics, and an attribute of the
  heat-pump electrical power sensor).
- **Improved: space heating at high modulation.** The lift now grows with heat
  output (+0.70 K per kW above the minimum-modulation output; zero at 30 %).
  Runs above 60 % modulation: v0.5.1 −10 %, v0.5.2 −1 %; low-load runs
  unchanged (−3 %). Normal DHW charges −9.5 % → −3.8 %, boosts −4.4 % → −3.3 %.
- `model_in_range` now True up to 75 % modulation (data covers up to 73 %).
- Expect daily heat-pump energy about +1 % on mild days and up to ~+5 % on
  cold days compared with v0.5.1.

### v0.5.1 — Heater during boost + space heating, compressor-job detection

Replayed minute-by-minute through this code against a reference electricity
meter. Space-heating runs and normal DHW charges are **unchanged** (identical
replay results to v0.5.0); only the cases below change. Entity IDs unchanged,
passive cooling unchanged.

- **Fixed: heater lost during boost + space heating.** In the heating season
  the controller restarts the compressor for the house while the heater
  finishes a boost charge (metered ≈ 5.8–6.4 kW together). v0.5.0 required the
  compressor to be off and dropped the heater for those 30–40 min, and computed
  the compressor with the DHW formula. Metered boost charges: v0.5.0 −18 % /
  −36 %, v0.5.1 **+6 % / −4 %**.
- **New: compressor job from the heat-generator temperature.** Tank charging if
  T_gen ≥ 44 °C, or while DHW status is 8 before the compressor has handed
  over; otherwise space heating. Fixes the ~10 min DHW-status lag on a
  heating→DHW switch (metered mixed run: v0.5.0 −20 %, v0.5.1 −6 %). Exposed in
  diagnostics as `compressor_on_dhw`, `dhw_handover_done`.
- **Restart safety:** the hand-over fallback (tank ≥ 50 °C) is only used when
  the charge's compressor phase was not observed live, and only tank-charging
  compressor time counts toward it — both restart cases are covered by tests.
- **`PARALLEL_UPDATES = 0`** declared on `sensor` and `binary_sensor` (HA
  integration quality scale); no behaviour change.
- Docs: the *Electric Heater Detection* section had still described the v0.4
  rule; now current.
- Known, unchanged: at > 50 % modulation (cold mornings) space heating reads
  ~9 % low on average — load-dependent COP term planned with cold-weather data.

### v0.5.0 — Electrical model calibrated against a reference electricity meter

Calibrated on 29 compressor runs of a reference installation against metered
electrical load (20 s resolution), and replayed minute-by-minute through
this code: **−5 % vs. the meter overall (v0.4.0: −12 %)**; space heating −7 %
(±0.10 kWh/run, was −19 % / ±0.18), DHW incl. heater −3 % (±0.15 kWh/charge,
was −8 % / ±0.47). Passive cooling is unchanged. Entity IDs are unchanged.

- **Compressor on/off from the WEZ operating message (DpId 20053).** On this
  bus 29051 (thermal power) and 20052 (modulation) are only polled every
  ~15 min, so runs were detected up to 16 min late and estimated up to 11 min
  past their end. 20053 is polled every ~75 s and matches the metered
  start/stop within ~1 min. Modulation remains the fallback.
- **Physics model replaces thermal ÷ COP.** P_el = Q_th(modulation) / COP,
  COP = η·T_gen/(T_gen − T_brine + Δ). Q_th is linear in modulation (7.1 kW at
  30 %, +0.186 kW/%, anchored on the datasheet span), T_brine is the existing
  *Ground-Loop Source Temperature* option. Power rises with modulation and with
  flow temperature (e.g. ~2.4 kW at 70 % / 35 °C). During DHW, modulation is
  derived from T_gen via the observed controller curve (70 % → 33 % between
  50 and 55.5 °C), because it falls continuously between the 15-min polls.
  The model value includes the brine/heating pumps; the compressor term is
  total − pump options, so the total matches the meter whatever they are set to.
- **`model_in_range` attribute** on *Heat Pump Electrical Power*: false when
  space heating runs above 45 % modulation — outside the measured envelope.
  On cold days the real draw is more likely higher than modelled (COP may
  fall further at high load; the brine may sag on long full-load runs).
- **Heater (Heizstab) rule rewritten.** ON only during a DHW charge whose
  setpoint is ≥ 55 °C (the weekly 62 °C boost), after the compressor has run
  in that charge and stopped, until the tank reaches setpoint. Matched both
  metered boosts (4.22–4.28 kW, 61 min) to ~1 min; removes the false ON at
  charge start and on the 3–15 min tail of normal 47 °C charges. Set
  *Electric Heater Rated Power* to your heater's measured or nameplate value.
- **Per-source datapoints.** The frame's group field is (function group,
  function number); DpIds 29051 (HC1/DHW/heat pump), 0 (outdoor/HC1/room
  unit) and 4005 now only accept their own source — fixes the 30-s drops of
  Current Heating Power to 0 every 15 min and the ~1 °C outdoor jumps.
  Rejected frames are counted in diagnostics (`source_mismatch_frames`).
- Not changed (known): the *Power Limit* sensor (DpId 8) is actually the heat
  generator return temperature on this bus (10/1/8); the *Dynamic COP*
  sensor still shows the legacy model and no longer feeds any energy value.

### v0.4.0 — HA 2026.9 crash fix + 2026.12 lifecycle compliance

**Upgrade recommended for anyone on HA 2026.9 or later.** Minimum supported
Home Assistant is now **2025.12**.

- **Fixes a crash that was occurring on every connection-state change.**
  Entities subscribed to dispatcher signals with a bare
  `lambda: self.async_write_ha_state()`. Home Assistant treats an undecorated
  callable as a *blocking* job and runs it in the executor thread pool, so
  `async_write_ha_state()` was reached from a `SyncWorker` thread — which
  HA 2026.9 rejects with a `RuntimeError` for custom integrations. All three
  targets (one of them in `HovalBaseEntity`, inherited by *every* sensor) are
  now `@callback`-decorated bound methods that run on the event loop.
- **Fixes a lifecycle pattern that becomes a hard error in HA 2026.12.**
  The integration combined a config-entry update listener with a reloading
  config-flow helper — deprecated since 2026.6. The listener and
  `_async_reload_entry()` are removed, `HovalCANOptionsFlow` now subclasses
  `OptionsFlowWithReload` so the framework owns the reload, and
  `_abort_if_unique_id_configured()` is called with `reload_on_update=False`.
  Options changes now trigger exactly one reload.
- Runtime state moved from `hass.data` to **`ConfigEntry.runtime_data`** with a
  typed `HovalConfigEntry` alias (ICS Bronze `runtime-data`). The coordinator's
  lifetime is now exactly the entry's lifetime. Diagnostics degrade gracefully
  when the entry is unloaded.
- Modernised two import paths: `DeviceInfo` now comes from
  `helpers.device_registry`, and platforms take
  `AddConfigEntryEntitiesCallback`.
- Manifest declares `"integration_type": "device"`; keys reordered for hassfest.
  `hacs.json` minimum raised from `2023.1.0` (which had become a packaging bug —
  it offered the integration to cores that cannot run it).
- **Tests: 241 → 317 checks across 5 suites.** New `test_thread_safety.py`
  reproduces the production crash, `test_config_flow.py` covers the flows plus
  21 AST-based lifecycle contracts, and `test_lifecycle.py` proves five
  consecutive setup/unload cycles leak no timers or tasks. Run everything with
  `python3 tests/run_all.py`.
- Audit: `AUDIT_v0.4.0.md`. It documents both defects and **corrects the
  supplied 0.3.3 audit**, which concluded the code was clear of breaking
  changes — it identified neither the crash nor the 2026.12 error, and
  contradicted itself on whether `_abort_if_unique_id_configured()` was used.

### v0.3.3 — Cold-start / stale-restore protection for the health index
- **Fixes a real defect** (inherited from known gap #9): after a restart the
  health sampler integrated store-seeded values as if they were live
  observations, fabricating (or missing) thermal energy for as long as the
  CAN bus took to re-broadcast. Because the hardware counters are endpoint-
  based and unaffected, this corrupted η while leaving the cycle rate
  correct — the exact decoupled signature the T² model reads as a fault,
  able to produce both false alarms and false reassurance.
- New `coordinator.is_restored(dp_id)` exposes the existing, self-clearing
  `_restored_dpids` tracking; the sampler marks such intervals **blind** and
  integrates nothing — no thermal energy, no mode seconds, no counter
  endpoints.
- Blind and over-long intervals are now **accounted as unobserved time**
  rather than discarded. A day with > 10 min unobserved is rejected with
  reason `stale_restore`, because Δ23009 includes energy the thermal
  integral cannot (a structural mismatch, not a data-quantity complaint).
  This also covers plain HA outages, which the v0.3.2 gap cap silently
  tolerated.
- Two-tier readiness: modulation and thermal power must always be live; the
  status/temperature gates additionally accept seeded values after a
  one-hour settle window, so a broadcast-on-change bus cannot deadlock
  sampling on a value that legitimately never changes.
- New attributes: `last_day_unobserved_h` (Health Status), plus
  `sampling_blind` and `open_day_unknown_s` in diagnostics.
- Tests: cold-start groups in both suites, including an **end-to-end
  reproduction of the defect** proving the pre-fix path integrates > 3 kWh
  of phantom heat and qualifies silently, while the fixed path rejects.
- Audit: `AUDIT_v0.3.3.md`, which also corrects an inaccurate claim in the
  v0.3.2 audit about gap-cap coverage.

### v0.3.2 — Heat-pump health index (measured, self-referential) + confidence
- **New entities:** Health Index T2, Health Status (enum), Health Confidence
  (%). Daily fusion of measured cycling rate (Δ DpId 2080) and measured
  Gütegrad η (∫29051 dt ÷ Δ23009, over water-side Carnot) via Hotelling's T²
  against the unit's own 90-day baseline — no absolute thresholds, no
  synthetic COP anywhere in the model. See "Heat Pump Health Index".
- **Health Confidence** quantifies certainty of the health *data* (baseline
  maturity, counter quantisation, qualifying-day yield, sensor consistency,
  covariance conditioning) — a noisy or immature index reads low confidence
  instead of pretending to be signal.
- New `health.py` module: pure statistical core (standalone-testable) + HA
  tracker (5-min sampling, own Store, debounced persistence, restart-safe,
  outage gaps never integrated). Health snapshot added to downloadable
  diagnostics.
- DpId 2080 (WEZ Switch Cycles) added to restart persistence so the health
  sampler has it immediately after a restart.
- **Optimisations (behaviour-neutral, proven by the unchanged v0.3.1 test
  suite):** memoised dispatcher-signal strings on the frame hot path;
  precomputed BE value-length table in the parser; generator-based rate
  windows.
- Tests: new `tests/test_health.py` (F-quantile closed form, mode gate, day
  aggregation, every rejection path, T²/status incl. ridge + self-masking
  guard, 45-day end-to-end simulation with 1 kWh-quantised counter, YoY
  anchor, confidence monotonicity, persistence round-trip) plus a
  health-tracker glue group in `tests/test_protocol.py`.
- Full audit: `AUDIT_v0.3.2.md`.

### v0.3.1 — COP model refinement (approach-k, regime blend), integrator re-sampling
- **New option: COP Approach Temperature k** (default 7.0 °C, range 0–15 °C).
  The lift correction becomes `(ref_lift + k) / (lift + k)` — preserving the
  calibrated anchor points exactly while saturating the curve at small lifts
  instead of diverging into the 8.5 clamp. `k = 0` reproduces the previous
  formula bit-for-bit. This is the calibration knob against the hardware
  counter (Total WEZ Electrical Energy, DpId 23009): raise k if the
  integration over-reads electricity, lower if it under-reads (±1 °C ≈ ∓2–3 %
  on space-heating electricity).
- **Ground-Loop Source Temperature default 12.5 → 16.5 °C** — measured on the
  analog brine gauge of a reference installation during an active DHW charge
  (deep borehole with summer passive-cooling recharge, small annual swing). A value
  you already saved in Options is **not** changed — the new default only
  applies to fresh installs or if you reset the field.
- **Blended regime transition (38–42 °C)** replaces the hard 40 °C split —
  removes the ~16–19 % step in Heat Pump Electrical Power mid-DHW-charge.
- **Energy integrators re-sample all COP inputs**: Heat Pump Electrical
  Energy and Total Electrical Energy now subscribe to modulation (20052) and
  T_gen (7) in addition to thermal power (29051), and their 60-second timer
  *commits* the open interval at freshly recomputed values (previously the
  Total's timer only refreshed the display and the HP integrator had no timer
  at all). Since CAN broadcasts only on change, this caps COP staleness in
  the integral at one minute — previously a constant-power DHW plateau was
  integrated end-to-end at the COP frozen at its start. The timers are
  guarded on the gateway connection, so downtime is still never integrated
  and startup/restore semantics are unchanged.
- **Expected effect vs. v0.3.0 at the defaults:** computed electrical
  consumption drops ≈ 7–9 % on DHW and ≈ 12–19 % on space heating (0 % where
  both formulas clamp) — the previous defaults systematically over-estimated.
  Counters are TOTAL_INCREASING lifetime values: history is not rewritten,
  only the accumulation rate changes from the upgrade onward. Note the
  changeover date when comparing Energy-dashboard periods across it.
- `unique_id`/`entity_id` of all entities unchanged — no dashboard edits.
- Tests: COP suite rewritten (anchor k-invariance, k=0 legacy equivalence,
  blend continuity/monotonicity, new defaults, clamp/guard edges); new
  integrator re-sampling group (COP change mid-plateau, tick commit,
  disconnect guard, no-arm-from-nothing); options tests extended for k.

### v0.3.0 — Auxiliary loads, configurable source temp, restart persistence
- **New options:** Ground-Loop Source Temperature (12.5 °C default, replaces the
  hardcoded COP source-temperature constant), Brine/Source Pump Power (30 W),
  Heating Circuit Pump Power (20 W), Standby Power (12 W).
- **New entities:** Brine Pump Power, Heating Pump Power, Standby Power (all
  kW). Brine/heating pump power is active whenever the compressor is drawing
  *or* the heating circuit is in passive/free cooling.
- **Total Electrical Power/Energy** now includes the two pumps and standby;
  the older `cooling_power_w` lump estimate is retired from the Total (it
  modelled the same pumps as one figure — see "Auxiliary Loads" above) but its
  own entity is unchanged, so its history isn't lost. Standby is never
  zero-filled, so the Total never reads an artificial 0 while the gateway is
  connected. `unique_id`/`entity_id` for both Total entities are **unchanged**
  — no dashboard changes needed.
- **New: coordinator-level restart persistence** (see "Restart Persistence"
  above) — closes a real gap where CAN's on-change-only broadcasting could
  leave Total Electrical Power at Unknown for a long time after a restart.
- Tests extended: new option defaults/overrides/clamping, `calculate_cop` with
  a custom source temperature, `heat_pump_active`/`pumps_active` transition
  logic, and a full save → restart → load → signal-replay → live-overwrite
  persistence round-trip against a functional in-memory `Store` stub.

### v0.2.8 — Total electrical zero-fills unknown inputs
- **Total Electrical Power/Energy now zero-fill unknown inputs** instead of
  reading *unknown* whenever any single input is absent. On CAN some datapoints
  (e.g. `status_dhw`) stay dormant until the heat pump engages, which previously
  blanked the total — and dropped passive-cooling energy — through long
  cooling-only spells. A genuinely dead/stalled link is still surfaced via the
  entity `available` state (connection + data watchdog), so this only affects
  not-yet-seen datapoints, where 0 is the honest contribution. The standalone
  *Heat Pump Electrical Power* sensor is unchanged (single-term, stays unknown
  until thermal power is first seen).

### v0.2.7 — Heizstab DHW-priority fix
- **Fixed false electric-heater (Heizstab) ON pulses** during heat-pump DHW
  charging. The detection now also requires the compressor to be off
  (modulation ≤ 1 %): under DHW priority a running compressor is itself heating
  the tank, so the Heizstab is reported off until the heat pump stops and
  finishes the charge electrically. This removes the spurious 4 kW spikes,
  including the compressor start-up window where the generator temperature lags
  below the tank and the previous temperature-only test briefly read true.
- The fix flows through automatically to **Electric Heater Power/Energy** and to
  **Total Electrical Power/Energy**, which all derive from the same
  `electric_heater_on` signal. (Energy counters correct going forward only;
  reset their stored state if you want a clean baseline.)
- Heater state now also recomputes on **Compressor Modulation** (DpId 20052)
  updates, so the off transition propagates immediately.
- Docs (README, CLAUDE.md) updated to document condition 4.

### v0.2.6 — Windowed health rates
- **New rate sensors** (diagnostic), giving an at-a-glance health read instead
  of raw cumulative counters: **Gateway Throughput** (decoded datapoints/min,
  sliding 60-min window) and **Gateway Framing Error Rate** (errors/hour,
  sliding 15-min window). Together with **Gateway Data Age** these form a
  RED-style triad — Rate (throughput), Errors (error rate), Duration
  (freshness) — that cleanly disambiguates "stream dirty" from "link down".
- Rates are computed from a bounded ring of 60-second snapshots (≈60 samples,
  hard-capped); restart-robust; report *unknown* during a short warm-up. The
  leading edge uses the live counters, so a stalled stream decays the rate to 0
  rather than freezing it. The cumulative counters are retained for exporters
  and for HA's own Derivative/Statistics helpers.
- A throughput-normalised *errors-per-decoded* ratio was deliberately **not**
  shipped: its denominator collapses exactly when the stream stalls (the worst
  moment), and for this near-constant-cadence device the windowed error *rate*
  conveys the same health without that instability.
- Rates added to the downloadable diagnostics; tests extended (pure rate
  function edge cases, property wiring with a deterministic clock, prune logic,
  sensor passthrough). Suite total: 86 assertions, all pass.

### v0.2.5 — Diagnostics / telemetry pack
- **New diagnostic sensor entities** (category *diagnostic*), promoting the
  health counters that were previously only attributes into first-class,
  recordable/alarmable states: **Gateway Data Age** (s), **Gateway Reconnects**,
  **Gateway Framing Errors**, and **Gateway Datapoints Decoded** (derive a
  rate for throughput). These are recorded to long-term statistics and are
  visible to state-based exporters (InfluxDB / Prometheus / MQTT); they stay
  available while disconnected so staleness is observable.
- **Downloadable config-entry diagnostics** (`diagnostics.py`): the
  Settings → Devices & Services → "Download diagnostics" button now returns a
  redacted JSON snapshot of connection health, options, derived states, and the
  last-seen value of every decoded datapoint — for incident triage without
  shell access. Host/IP and unique_id are redacted.
- Tests extended for the snapshot structure, host redaction, missing-coordinator
  handling, and each diagnostic sensor's value wiring.

### v0.2.4 — Passive cooling energy tracking
- **New: passive ("free") cooling power & energy.** When the Heating Circuit
  Status (DpId 2051) reports passive cooling (value 9), the circulation-pump
  draw is now tracked. Two new entities are added — **Passive Cooling Power**
  (kW) and **Passive Cooling Energy** (kWh, cumulative) — and the term is also
  folded into **Total Electrical Power** and **Total Electrical Energy**.
- **New option: Passive Cooling Power (W)** — configurable in the integration
  options, range 0–500 W, default 100 W (set to your circulation-pump draw).
  Stored in watts; converted to kW internally.
- The cooling term is purely additive: passive cooling runs with the compressor
  off, so it does not overlap the COP-based heat-pump term (which is 0 when the
  compressor is idle). Installations without a cooling circuit are unaffected —
  unknown cooling status is treated as 0 W, so the electrical totals never
  regress.
- Tests extended (`tests/test_protocol.py`) covering the new config property,
  status detection, edge-triggered dispatch, the combined-power formula, the
  no-regression rule, and the energy integration.

### v0.2.3 — Frame-integrity pass
- **Fix: a value byte-pair equal to the frame markers could mis-frame data.**
  The receiver previously split the stream only on the start marker (`FF 01`),
  so a datapoint value containing `FF 01` (or, after the v0.2.2 cleanup, ending
  in `FF 02`) could corrupt that frame and occasionally the next one. The
  receiver is now a **length-aware parser**: for every monitored fixed-width
  datapoint the value length comes from the type table and the `FF 02`
  end-marker position is verified, so in-value `FF 01`/`FF 02` can no longer
  corrupt a monitored sensor. Variable-length (STR) and unmapped frames fall
  back to end-marker scanning; a frame whose end-marker is misplaced is counted
  as a desync and the parser resyncs to the next start marker — a monitored
  sensor is never updated from a mis-delimited frame (at worst a sample is
  dropped).
- **Observability:** the diagnostic connectivity sensor now also exposes
  `framing_errors` (cumulative desync count) so frame health is alarmable.
- **Tests:** added `tests/test_protocol.py` — a standalone suite (no Home
  Assistant install required) covering the COP model, numeric decoder,
  adversarial framing (in-value markers, split reads, desync recovery, LE/STR),
  the connection watchdog, and integrator arithmetic.

### v0.2.2 — Reliability / industrial-hardening pass
- **Fix: integration silently stopped recording data until manual reload.** The
  TCP read loop treated a half-open connection (gateway reboot / Wi-Fi drop with
  no FIN/RST) as normal silence and looped forever, leaving every sensor frozen
  while still reporting "available". Added a **byte-level inactivity watchdog**
  (reconnect after 90 s with no bytes) plus a **data-level watchdog** (reconnect
  after 300 s with no *decodable* datapoint, catching a live-but-desynced
  stream), and enabled tuned **TCP keep-alive** on the socket.
- **Fix: false energy spike after a reconnect.** Energy integrators now discard
  the open interval on disconnect, so the first sample after recovery no longer
  integrates the entire downtime as one lump of kWh.
- **Fix: energy totals corrupted by wall-clock steps.** All energy integration
  now uses a **monotonic clock** instead of `datetime.now()`; NTP/DST steps can
  no longer lose energy (backward step) or over-count (forward step).
- **Hardening: bounded RX buffer.** The receive buffer is now capped (64 KiB)
  and resynced on overflow, removing an unbounded-growth / memory-exhaustion
  path when the frame separator never appears.
- **Hardening: reconnect storm control.** Reconnects use capped exponential
  backoff with jitter (10 → 120 s), and repeated failure logs are de-duplicated
  (first at WARNING, repeats at DEBUG, recovery announced) to prevent log flood.
- **Lifecycle: tracked background task.** The reader task is now owned by the
  config entry, so it is reliably cancelled on unload/shutdown (no orphaned
  task warnings).
- **Observability: new `binary_sensor.hoval_can_gateway_connection`**
  (diagnostic, device-class connectivity). Reports OFF on disconnect and exposes
  `last_data_age_seconds`, `reconnect_count`, and `last_error` — suitable as an
  ICS staleness/health alarm source.

### v0.2.1
- **Dynamic COP** replaces fixed configurable COP. Calculated from `compressor_modulation` and `heat_generator_temperature` using a two-regime piecewise model with live temperature-lift correction
- New sensor: `sensor.hoval_can_heat_pump_cop`
- **Electric Heater Rated Power** now configurable via Configure menu (0.5–12.0 kW, default 3.0 kW)
- COP removed from options — it is now fully automatic

### v0.2.0
- Heat Pump Electrical Power/Energy, Total Electrical Power/Energy
- Options flow (configurable COP — superseded in v0.2.1)
- All energy sensors persistent

### v0.1.x
- Initial release, persistent energy fixes

---

## License
MIT
