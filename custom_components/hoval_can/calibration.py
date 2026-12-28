"""Calibration of the electrical model against the house meter (v0.5.7).

Pure Python: no Home Assistant, no clock, no I/O, no numpy. The Home Assistant
side (sampling, files, nightly job, notices) is calibration_tracker.py.

Principle
  When the compressor starts, stops or changes speed, the house load jumps
  within minutes. Each measured jump is compared with the calculated one. The
  slow rest of the house load cancels out; fast disturbances are handled by
    * weighting each jump by the unrest of the house around it, and
    * a mixture likelihood: about 1 jump in 4 is expected to be disturbed.

Chain
  Minute → find_jumps() → Jump (kept) → estimate() → Estimate
         → close_month() → record per month → wear_status()
                         → next_correction() (only when switched on)

All jumps are compared with the REFERENCE model (coordinator.
heat_pump_reference_kw), which never contains the automatic correction. Drift
against it is wear; the correction can therefore not hide wear.

Deviations are fractions: +0.02 = the meter shows 2 % more than the model.
"""
from __future__ import annotations

import math
from dataclasses import astuple, dataclass, field, fields
from statistics import median
from typing import Any, Iterable, Sequence

from .const import (
    BRINE_REF_C, CAL_BRINE_PRIOR, CAL_BRINE_SLOPE_RANGE_K, CAL_CLEAN_SHARE,
    CAL_DONE_MARGIN, CAL_NEAR_MIN, MODEL_FORMULA, brine_correction_k, model_elec_kw,
    CAL_EDGE_MIN_KW, CAL_FOLDS, CAL_HIGH_SPEED_PCT, CAL_JUMP_KEEP_DAYS,
    CAL_LIMIT, CAL_MAX_SOLAR_KW, CAL_MAX_STEP, CAL_MIN_DAYS, CAL_MIN_JUMPS, CAL_NOISE_CAP_KW,
    CAL_NOISE_FLOOR_KW, CAL_NOISE_SHARE, CAL_OUTLIER_KW, CAL_PRIOR,
    CAL_SPEED_MIN_KW, CAL_SPEED_QUIET_KW, CAL_UNCERTAINTY_MAX,
    CAL_WINDOW_DAYS, MODEL_MIN_MODULATION, WEAR_CHECK, WEAR_CONDITION_NOISE,
    WEAR_INFLATION, WEAR_MIN_COVERAGE_DAYS, WEAR_MIN_DRIFT, WEAR_MIN_MONTHS,
    WEAR_SIGMAS, WEAR_SUDDEN, WEAR_SUDDEN_MIN_MONTHS, WEAR_SUDDEN_SIGMAS,
)

HEATING, HIGH_SPEED, HOT_WATER = "heating", "high_speed", "hot_water"
KINDS = (HEATING, HIGH_SPEED, HOT_WATER)
EDGE_BEFORE, EDGE_AFTER = 12, 16      # minutes needed around a jump


# ── Input ─────────────────────────────────────────────────────────────────
@dataclass
class Minute:
    """One line of the minute log. None = unknown."""
    t: int                              # minutes since 1970-01-01 UTC
    house: float | None = None          # kW, meter
    solar: float | None = None          # kW, panels
    ref: float | None = None            # kW, model incl. pumps, uncorrected
    used: float | None = None           # kW, model incl. automatic correction
    on: int | None = None               # compressor running
    water: int = 0                      # compressor works on the tank
    speed: float | None = None          # modulation the model uses, %
    live: int = 0                       # 1 = speed comes from the live datapoint
    t_gen: float | None = None
    brine_in: float | None = None
    brine_out: float | None = None
    outdoor: float | None = None
    heater: float = 0.0                 # kW, electric heater
    pump: float = 0.0                   # kW, heating pump during a pause
    cooling: int = 0                    # passive cooling
    # v0.5.8: not used by the calibration, kept for the health index
    flow: float | None = None           # supply °C
    ret: float | None = None            # return °C
    heat: float | None = None           # Hoval's heat value, kW
    heat_age: int | None = None         # minutes since it was received, None = old
    heat_total: int | None = None       # Hoval's heat counter, raw
    elec_total: int | None = None       # Hoval's electricity counter, kWh
    starts: int | None = None
    hours: int | None = None            # operating hours, raw
    pump_speed: int | None = None       # raw, meaning not confirmed
    tank: float | None = None           # hot water °C
    hc: int | None = None               # heating circuit status
    hw: int | None = None               # hot water status
    brine_used: float | None = None     # brine the reference was calculated with
    source: float | None = None         # source temperature setting
    formula: int | None = None          # MODEL_FORMULA of `ref`


MINUTE_FIELDS = tuple(f.name for f in fields(Minute))
_INT_FIELDS = {"t", "on", "water", "live", "cooling", "heat_age", "heat_total",
               "elec_total", "starts", "hours", "pump_speed", "hc", "hw", "formula"}
_DEFAULTS = {f.name: f.default for f in fields(Minute)}


def minute_to_row(m: Minute) -> str:
    out = []
    for name, v in zip(MINUTE_FIELDS, astuple(m)):
        if v is None:
            out.append("")
        elif name in _INT_FIELDS:
            out.append(str(int(v)))
        else:
            out.append(f"{v:.3f}".rstrip("0").rstrip("."))
    return ",".join(out)


def minute_from_row(header: Sequence[str], line: str) -> Minute | None:
    """Tolerant: unknown columns are ignored, a damaged line gives None."""
    parts = line.strip().split(",")
    if len(parts) != len(header):
        return None
    kw: dict[str, Any] = {}
    try:
        for name, raw in zip(header, parts):
            if name not in _DEFAULTS:
                continue
            if raw == "":
                kw[name] = None if name == "t" else _DEFAULTS[name]
            else:
                x = float(raw)
                if not math.isfinite(x):
                    return None
                kw[name] = int(x) if name in _INT_FIELDS else x
        return Minute(**kw) if kw.get("t") else None
    except (TypeError, ValueError):
        return None


def basis_key(source_c: float, pump_kw: float, brine: bool, solar: bool) -> str:
    """Everything the reference depends on besides the measured values. Results
    are only comparable with the same key."""
    return (f"formula {MODEL_FORMULA}, source {source_c:g} °C, pump "
            f"{1000 * pump_kw:.0f} W, brine {'on' if brine else 'off'}, "
            f"solar {'on' if solar else 'off'}")


def to_basis(minutes: Iterable[Minute], source_c: float, pump_kw: float,
             brine: bool, held: float | None = None) -> float | None:
    """Bring logged minutes to the present formula and settings (in place).

    Lines of v0.5.7 have no source, formula or brine_used: they were written with
    formula 1; the source is taken as unchanged; the brine is the last logged one.
    Returns the last brine value for the next call."""
    for m in minutes:
        held = m.brine_used if m.brine_used is not None else (
            m.brine_in if m.brine_in is not None else held)
        if m.pump > 0.0:
            m.pump = pump_kw
        had_brine = m.brine_used is not None or (m.formula is None and held is not None)
        same = ((m.formula or 1) == MODEL_FORMULA
                and (m.source is None or abs(m.source - source_c) < 0.01)
                and (brine or not had_brine))
        if m.on and not same and m.speed is not None and m.t_gen is not None:
            shift = brine_correction_k(held) if brine and held is not None else 0.0
            m.ref = model_elec_kw(m.speed, m.t_gen, source_c + shift)
            m.formula, m.source = MODEL_FORMULA, source_c
    return held


# ── Jumps ─────────────────────────────────────────────────────────────────
@dataclass
class Jump:
    """One usable jump. kW differences after − before."""
    t: int                              # minutes since 1970-01-01 UTC
    kind: int                           # 0 start/stop, 1 speed change
    dy: float                           # meter
    heating: float                      # model, heating part
    water: float                        # model, hot water part
    speed: float                        # heating part × speed above minimum
    noise: float                        # unrest of the house, kW
    brine: float | None = None          # brine inlet, °C
    outdoor: float | None = None
    near: int = 0                       # another change within CAL_NEAR_MIN (v0.5.8)

    @property
    def day(self) -> int:
        return self.t // 1440

    @property
    def is_water(self) -> bool:
        return abs(self.water) > abs(self.heating)

    @property
    def is_high_speed(self) -> bool:
        return not self.is_water and abs(self.speed) >= CAL_SPEED_MIN_KW

    @property
    def sigma(self) -> float:
        return CAL_NOISE_FLOOR_KW + CAL_NOISE_SHARE * min(self.noise, CAL_NOISE_CAP_KW)


JUMP_FIELDS = tuple(f.name for f in fields(Jump))


def jump_to_list(j: Jump) -> list[Any]:
    return [round(v, 4) if isinstance(v, float) else v for v in astuple(j)]


def jump_from_list(raw: Any) -> Jump | None:
    if not isinstance(raw, (list, tuple)) or len(raw) not in (9, len(JUMP_FIELDS)):
        return None                     # 9 = stored by v0.5.7, without `near`
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in raw[:7]):
        return None
    j = Jump(*raw)
    j.t, j.kind = int(j.t), int(j.kind)
    return j


def speed_share(modulation: float | None) -> float:
    """0 at minimum speed, 1 at CAL_HIGH_SPEED_PCT."""
    m = min(90.0, max(MODEL_MIN_MODULATION, modulation or 0.0))
    return (m - MODEL_MIN_MODULATION) / (CAL_HIGH_SPEED_PCT - MODEL_MIN_MODULATION)


def _std(v: Sequence[float], ddof: int = 0) -> float:
    n = len(v)
    if n <= ddof or n == 0:
        return 0.0
    mean = sum(v) / n
    return math.sqrt(sum((x - mean) ** 2 for x in v) / (n - ddof))


def _speed_changes(grid: list[Minute | None], n: int) -> list[int]:
    """Minutes at which a RUNNING compressor changes its speed clearly between
    two quiet phases. Needs the live speed: the polled one arrives up to
    20 minutes late and would be paired with the wrong meter jump."""
    size = [0.0] * n
    for i in range(6, n - 7):
        w = grid[i - 6:i + 8]
        if any(x is None or not x.on or not x.live or x.ref is None for x in w):
            continue
        a, b = [x.ref for x in w[:6]], [x.ref for x in w[8:]]
        step = abs(median(b) - median(a))
        if step > CAL_SPEED_MIN_KW and max(_std(a, 1), _std(b, 1)) < CAL_SPEED_QUIET_KW:
            size[i] = step
    out, last = [], -99
    for i in range(n):
        if size[i] > 0.0 and i - last >= 8:
            w = size[i:i + 6]
            last = i + w.index(max(w))
            out.append(last)
    return out


def find_jumps(
    minutes: Iterable[Minute], after: int, solar_used: bool,
) -> tuple[list[Jump], dict[str, int], int]:
    """Usable jumps later than minute `after`.

    Returns (jumps, reasons why others were left out, last minute examined).
    The last CAL_DONE_MARGIN minutes are left for the next call, so a run in
    progress is simply finished the next time."""
    by_t = {m.t: m for m in minutes}
    if not by_t:
        return [], {}, after
    t0, t1 = min(by_t), max(by_t)
    n = t1 - t0 + 1
    grid = [by_t.get(t0 + i) for i in range(n)]
    places = []
    for i in range(1, n):
        a, b = grid[i - 1], grid[i]
        if a and b and a.on is not None and b.on is not None and a.on != b.on:
            places.append((i, 0))
    places += [(i, 1) for i in _speed_changes(grid, n)]
    jumps: list[Jump] = []
    left_out: dict[str, int] = {}
    done = max(after, t1 - CAL_DONE_MARGIN)
    for i, kind in sorted(places):
        t = t0 + i
        if t <= after or t > done:
            continue
        j = _make_jump(grid, i, kind, solar_used)
        if isinstance(j, str):
            left_out[j] = left_out.get(j, 0) + 1
        else:
            # Marked, not rejected: the model step uses the same minutes, so both
            # changes are in it. Rejecting them cost 40 % of the jumps, changed
            # heating by 0.1 points and doubled the uncertainty at high speed.
            j.near = int(any(0 < abs(k - i) <= CAL_NEAR_MIN for k, _ in places))
            jumps.append(j)
    return jumps, left_out, done


def _make_jump(grid, i: int, kind: int, solar_used: bool) -> Jump | str:
    """Jump at index i, or the reason why it cannot be used."""
    if i < EDGE_BEFORE or i + EDGE_AFTER >= len(grid):
        return "gap"
    span = grid[i - 8:i + 9]
    # Restart, lost connection: state before or after is not certain.
    if sum(x is None or x.on is None or x.ref is None for x in span) > 1:
        return "gap"
    span = [x for x in span if x is not None]
    if any(x.heater > 0.0 for x in span):
        return "electric_heater"
    if any(x.cooling for x in span):
        return "passive_cooling"
    if solar_used:
        sun = [x.solar for x in span if x.solar is not None]
        if len(sun) < len(span) / 2:
            return "solar_unknown"
        if median(sun) >= CAL_MAX_SOLAR_KW:
            return "strong_sun"
    before = [x for x in grid[i - 8:i - 2] if x and x.ref is not None and x.on is not None]
    after = [x for x in grid[i + 3:i + 9] if x and x.ref is not None and x.on is not None]
    if kind == 0 and any(x.on for x in before) and any(x.on for x in after):
        return "short_run"
    if (sum(x.house is not None for x in before) < 3
            or sum(x.house is not None for x in after) < 3):
        return "meter_missing"

    def step(f) -> float:
        return median(f(x) for x in after) - median(f(x) for x in before)

    # The heating pump is part of the model while the compressor runs and a
    # load of its own (`pump`) during a pause.
    heating = step(lambda x: 0.0 if x.water else x.ref)
    water = step(lambda x: x.ref if x.water else 0.0)
    speed = step(lambda x: 0.0 if x.water else x.ref * speed_share(x.speed))
    pause = step(lambda x: x.pump)
    if kind == 0:
        if abs(heating + water) < CAL_EDGE_MIN_KW:
            return "too_small"
        # A polled speed is up to 20 minutes old: fine at minimum speed, but it
        # would invent a deviation at high speed.
        if abs(speed) >= CAL_SPEED_MIN_KW and any(x.on and not x.live for x in before + after):
            return "speed_uncertain"
        if abs(water) > abs(heating):
            water += pause
        else:
            heating += pause
    if min(abs(heating), abs(water)) > 0.2 * max(abs(heating), abs(water)):
        return "mixed"
    hb = [x for x in before if x.house is not None]
    ha = [x for x in after if x.house is not None]
    dy = median(x.house for x in ha) - median(x.house for x in hb)
    noise = math.hypot(_std([x.house - x.ref for x in hb]),
                       _std([x.house - x.ref for x in ha]))
    brine = [x.brine_in for x in span if x.on and x.brine_in is not None]
    outdoor = [x.outdoor for x in span if x.outdoor is not None]
    return Jump(grid[i].t, kind, dy, heating, water, speed, noise,
                median(brine) if brine else None,
                median(outdoor) if outdoor else None)


# ── Fit ───────────────────────────────────────────────────────────────────
@dataclass
class Fit:
    value: list[float]
    error: list[float]                  # 1 standard error
    n: int


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gauss with pivoting for the small systems used here."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        if abs(m[c][c]) < 1e-12:
            raise ZeroDivisionError("singular")
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _inverse(a: list[list[float]]) -> list[list[float]]:
    n = len(a)
    cols = [_solve(a, [1.0 if i == j else 0.0 for i in range(n)]) for j in range(n)]
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def _nll(e: float, s: float) -> float:
    good = CAL_CLEAN_SHARE * math.exp(-0.5 * (e / s) ** 2) / s
    bad = (1 - CAL_CLEAN_SHARE) * math.exp(-0.5 * (e / CAL_OUTLIER_KW) ** 2) / CAL_OUTLIER_KW
    return -math.log(good + bad + 1e-9)


def fit(rows: list[tuple[float, tuple[float, ...], float, int]],
        prior: Sequence[float]) -> Fit | None:
    """Robust fit of  dy − x₀ = Σ xₖ·θₖ  (θ = deviation from the model).

    rows: (rest = dy − model, x, sigma, day). Two-component mixture (clean /
    disturbed jump) solved by expectation-maximisation with a weak prior at 0.
    Standard errors: sandwich formula grouped by day, because the jumps of one
    day share the same household."""
    k = len(prior)
    if len(rows) < 5:
        return None
    p0 = [1.0 / p ** 2 for p in prior]
    best: tuple[float, list[float]] | None = None
    for start in (0.0, -0.04, 0.05):
        th = [start] + [0.0] * (k - 1)
        for _ in range(60):
            a = [[p0[i] if i == j else 0.0 for j in range(k)] for i in range(k)]
            b = [0.0] * k
            for rest, x, s, _d in rows:
                e = rest - sum(u * v for u, v in zip(x, th))
                good = CAL_CLEAN_SHARE * math.exp(-0.5 * (e / s) ** 2) / s
                bad = ((1 - CAL_CLEAN_SHARE)
                       * math.exp(-0.5 * (e / CAL_OUTLIER_KW) ** 2) / CAL_OUTLIER_KW)
                r = good / (good + bad + 1e-300)
                w = r / s ** 2 + (1 - r) / CAL_OUTLIER_KW ** 2
                for i in range(k):
                    b[i] += w * x[i] * rest
                    for j in range(k):
                        a[i][j] += w * x[i] * x[j]
            new = _solve(a, b)
            move = max(abs(u - v) for u, v in zip(new, th))
            th = new
            if move < 1e-6:
                break
        cost = (sum(_nll(rest - sum(u * v for u, v in zip(x, th)), s)
                    for rest, x, s, _d in rows)
                + 0.5 * sum(p * t * t for p, t in zip(p0, th)))
        if best is None or cost < best[0]:
            best = (cost, th)
    th = best[1]
    # Curvature (numerically, of the true likelihood) and scores per day.
    hess = [[p0[i] if i == j else 0.0 for j in range(k)] for i in range(k)]
    score: dict[int, list[float]] = {}
    for rest, x, s, day in rows:
        e = rest - sum(u * v for u, v in zip(x, th))
        h = 1e-4
        up, mid, dn = _nll(e + h, s), _nll(e, s), _nll(e - h, s)
        d1, d2 = (up - dn) / (2 * h), (up - 2 * mid + dn) / h ** 2
        g = score.setdefault(day, [0.0] * k)
        for i in range(k):
            g[i] += d1 * x[i]
            for j in range(k):
                hess[i][j] += d2 * x[i] * x[j]
    try:
        inv = _inverse(hess)
    except ZeroDivisionError:
        return None
    days = len(score)
    small = days / max(1, days - k)
    meat = [[small * sum(g[i] * g[j] for g in score.values()) + (p0[i] if i == j else 0.0)
             for j in range(k)] for i in range(k)]
    err = []
    for i in range(k):
        var = sum(inv[i][a] * meat[a][b] * inv[i][b] for a in range(k) for b in range(k))
        err.append(math.sqrt(var) if var > 0 and inv[i][i] > 0 else float("inf"))
    # combined error of heating + speed part (value at high speed)
    if k >= 2:
        c = [1.0, 1.0] + [0.0] * (k - 2)
        v = [sum(inv[i][j] * c[j] for j in range(k)) for i in range(k)]
        var = sum(v[a] * meat[a][b] * v[b] for a in range(k) for b in range(k))
        err.append(math.sqrt(var) if var > 0 else float("inf"))
    return Fit(th, err, len(rows))


def _heating_rows(jumps: Iterable[Jump]):
    return [(j.dy - j.heating - j.water, (j.heating, j.speed), j.sigma, j.day)
            for j in jumps if not j.is_water]


def _water_rows(jumps: Iterable[Jump]):
    return [(j.dy - j.heating - j.water, (j.water,), j.sigma, j.day)
            for j in jumps if j.is_water]


# ── Estimates ─────────────────────────────────────────────────────────────
@dataclass
class Estimate:
    """Deviation meter − model for the three operating ranges (fractions)."""
    value: dict[str, float | None] = field(default_factory=lambda: dict.fromkeys(KINDS))
    error: dict[str, float | None] = field(default_factory=lambda: dict.fromkeys(KINDS))
    jumps: dict[str, int] = field(default_factory=lambda: dict.fromkeys(KINDS, 0))
    days: dict[str, int] = field(default_factory=lambda: dict.fromkeys(KINDS, 0))

    def enough(self, kind: str) -> bool:
        """Enough jumps on enough different days. The high-speed value is built
        on the heating value and needs both."""
        return (self.value[kind] is not None and self.error[kind] is not None
                and self.jumps[kind] >= CAL_MIN_JUMPS[kind]
                and self.days[kind] >= CAL_MIN_DAYS
                and (kind != HIGH_SPEED or self.enough(HEATING)))

    def usable(self, kind: str) -> bool:
        """Enough data and certain enough to be shown and used."""
        return self.enough(kind) and self.error[kind] <= CAL_UNCERTAINTY_MAX[kind]


def estimate(jumps: Sequence[Jump], until: int, days: dict[str, int] | None = None) -> Estimate:
    """Fit over the window of each range, ending at minute `until`."""
    win = days or CAL_WINDOW_DAYS
    est = Estimate()
    heat = [j for j in jumps if not j.is_water and until - win[HEATING] * 1440 < j.t <= until]
    water = [j for j in jumps if j.is_water and until - win[HOT_WATER] * 1440 < j.t <= until]
    est.jumps = {HEATING: len(heat), HIGH_SPEED: sum(j.is_high_speed for j in heat),
                 HOT_WATER: len(water)}
    est.days = {HEATING: len({j.day for j in heat}),
                HIGH_SPEED: len({j.day for j in heat if j.is_high_speed}),
                HOT_WATER: len({j.day for j in water})}
    f = fit(_heating_rows(heat), CAL_PRIOR[:2])
    if f:
        est.value[HEATING], est.error[HEATING] = f.value[0], f.error[0]
        est.value[HIGH_SPEED], est.error[HIGH_SPEED] = f.value[0] + f.value[1], f.error[2]
    f = fit(_water_rows(water), CAL_PRIOR[2:])
    if f:
        est.value[HOT_WATER], est.error[HOT_WATER] = f.value[0], f.error[0]
    return est


def brine_slope(jumps: Sequence[Jump]) -> dict[str, float | None]:
    """Remaining effect of the brine temperature per K (information only).

    Learned only once the brine has varied enough; the model keeps its present
    brine rule until this has been checked with a full winter and summer."""
    use = [j for j in jumps if not j.is_water and j.brine is not None]
    out: dict[str, float | None] = {"range_k": None, "per_k": None, "error": None}
    if len(use) < CAL_MIN_JUMPS[HEATING]:
        return out
    b = sorted(j.brine for j in use)
    out["range_k"] = round(b[int(0.95 * (len(b) - 1))] - b[int(0.05 * (len(b) - 1))], 1)
    if out["range_k"] < CAL_BRINE_SLOPE_RANGE_K:
        return out
    f = fit([(j.dy - j.heating, (j.heating, j.speed, j.heating * (j.brine - BRINE_REF_C)),
              j.sigma, j.day) for j in use], (*CAL_PRIOR[:2], CAL_BRINE_PRIOR))
    if f and f.error[2] < float("inf"):
        out["per_k"], out["error"] = round(f.value[2], 4), round(f.error[2], 4)
    return out


# ── Automatic correction ──────────────────────────────────────────────────
def no_correction() -> dict[str, float]:
    return dict.fromkeys(KINDS, 0.0)


def correction_factor(corr: dict[str, float], hot_water: bool,
                      modulation: float | None) -> float:
    """Factor on the model power. 1.0 with all corrections at 0."""
    if hot_water:
        return 1.0 + corr[HOT_WATER]
    c = corr[HEATING] + (corr[HIGH_SPEED] - corr[HEATING]) * speed_share(modulation)
    lim = max(CAL_LIMIT.values())
    return 1.0 + min(lim, max(-lim, c))


def _loss(jumps: Iterable[Jump], corr: dict[str, float]) -> float:
    total = 0.0
    for j in jumps:
        rest = (j.dy - j.heating * (1 + corr[HEATING]) - j.water * (1 + corr[HOT_WATER])
                - j.speed * (corr[HIGH_SPEED] - corr[HEATING]))
        total += _nll(rest, j.sigma)
    return total


def _toward(now: dict[str, float], est: Estimate, kinds: Iterable[str]) -> dict[str, float]:
    new = dict(now)
    for k in kinds:
        if est.value[k] is None:
            continue
        step = min(CAL_MAX_STEP, max(-CAL_MAX_STEP, est.value[k] - now[k]))
        new[k] = min(CAL_LIMIT[k], max(-CAL_LIMIT[k], now[k] + step))
    return new


def next_correction(jumps: Sequence[Jump], until: int, now: dict[str, float],
                    est: Estimate) -> tuple[dict[str, float], dict[str, str]]:
    """Correction for the coming month and the reason per range.

    Rules (concept section 4): enough jumps, certain enough, at most 1 point per
    month, total limits, and it must predict days it was not fitted to better
    than the present value does (folds of whole days)."""
    new, why = dict(now), {}
    for group in ((HEATING, HIGH_SPEED), (HOT_WATER,)):
        ok = []
        for k in group:
            if not est.enough(k):
                why[k] = "not_enough_data"
            elif est.error[k] > CAL_UNCERTAINTY_MAX[k]:
                why[k] = "too_uncertain"
            else:
                ok.append(k)
        if not ok:
            continue
        win = CAL_WINDOW_DAYS[group[0]] * 1440
        water = group[0] == HOT_WATER
        use = [j for j in jumps if j.is_water == water and until - win < j.t <= until]
        gain = 0.0
        for f in range(CAL_FOLDS):
            learn = [j for j in use if j.day % CAL_FOLDS != f]
            test = [j for j in use if j.day % CAL_FOLDS == f]
            if test:
                trial = _toward(now, estimate(learn, until), ok)
                gain += _loss(test, now) - _loss(test, trial)
        if gain <= 0.0:
            for k in ok:
                stuck = (abs(now[k]) >= CAL_LIMIT[k] - 1e-9
                         and abs(est.value[k]) > abs(now[k]) and est.value[k] * now[k] > 0)
                why[k] = "limit_reached" if stuck else "not_better_on_unseen_days"
            continue
        new = _toward(new, est, ok)
        for k in ok:
            why[k] = "limit_reached" if abs(new[k]) >= CAL_LIMIT[k] - 1e-9 else "updated"
    return new, why


# ── Months ────────────────────────────────────────────────────────────────
def prune(jumps: list[Jump], now: int) -> list[Jump]:
    return [j for j in jumps if j.t > now - CAL_JUMP_KEEP_DAYS * 1440]


def month_record(month: str, jumps: Sequence[Jump], start: int, end: int,
                 days_covered: float) -> dict[str, Any]:
    """Closed month [start, end). `values` (percent) are shown and stored in the
    statistics; `month_only` feeds the wear check and does not overlap."""
    est = estimate(jumps, end - 1)
    own_jumps = [j for j in jumps if start <= j.t < end]
    own = estimate(own_jumps, end - 1, dict.fromkeys(KINDS, 400))
    brine = {}
    for water, name in ((False, HEATING), (True, HOT_WATER)):
        b = [j.brine for j in own_jumps if j.is_water == water and j.brine is not None]
        brine[name] = round(sum(b) / len(b), 2) if b else None
    return {
        "month": month,
        "values": {f"deviation_{k}": round(100 * est.value[k], 2) if est.usable(k) else None
                   for k in KINDS},
        "error": {k: _pct(est.error[k]) for k in KINDS},
        "jumps": est.jumps,
        "days_covered": round(days_covered, 1),
        "month_only": {
            k: {"value": round(own.value[k], 5), "error": round(own.error[k], 5),
                "brine": brine[k], "jumps": own.jumps[k]}
            for k in (HEATING, HOT_WATER)
            if own.value[k] is not None and math.isfinite(own.error[k])
            and own.jumps[k] >= (20 if k == HEATING else 6)
        },
    }


def _pct(v: float | None) -> float | None:
    return None if v is None or not math.isfinite(v) else round(100 * v, 2)


# ── Wear ──────────────────────────────────────────────────────────────────
def _month_index(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:7]) - 1


def _regress(rows: list[tuple[float, list[float], float]], prior: Sequence[float]):
    """Weighted regression with priors → (θ, covariance scaled by the scatter)."""
    k = len(prior)
    a = [[1 / prior[i] ** 2 if i == j else 0.0 for j in range(k)] for i in range(k)]
    b = [0.0] * k
    for y, x, s in rows:
        for i in range(k):
            b[i] += x[i] * y / s ** 2
            for j in range(k):
                a[i][j] += x[i] * x[j] / s ** 2
    cov = _inverse(a)
    th = [sum(cov[i][j] * b[j] for j in range(k)) for i in range(k)]
    rss = sum(((y - sum(u * v for u, v in zip(x, th))) / s) ** 2 for y, x, s in rows)
    scale = max(1.0, rss / max(1, len(rows) - k))
    return th, [[c * scale for c in r] for r in cov]


def wear_status(months: Sequence[dict[str, Any]], basis: str | None = None) -> dict[str, Any]:
    """Drift of the monthly deviation against the frozen reference model.

    deviation = level(heating | hot water) + brine effect + drift · years.
    Without the brine term, seasons look like wear (70 % false alarms in the
    simulation against 2 % with it)."""
    obs = []                                    # (month, value, x, sigma)
    # Months of another formula or setting would look like wear (v0.5.8).
    same = [m for m in months if basis is None or m.get("basis") == basis]
    good = [m for m in same if m.get("days_covered", 0) >= WEAR_MIN_COVERAGE_DAYS
            and m.get("month_only")]
    out: dict[str, Any] = {"status": "learning", "months": len(good),
                           "months_needed": WEAR_MIN_MONTHS,
                           "months_other_basis": len(months) - len(same),
                           "drift_per_year": None, "drift_total": None, "sudden": None}
    if not good:
        return out
    t0 = _month_index(good[0]["month"])
    for m in good:
        t = (_month_index(m["month"]) - t0) / 12.0
        for k, v in m["month_only"].items():
            brine = 0.0 if v.get("brine") is None else v["brine"] - BRINE_REF_C
            obs.append((m["month"], v["value"],
                        [float(k == HEATING), float(k == HOT_WATER), brine, t],
                        math.hypot(v["error"], WEAR_CONDITION_NOISE)))
    # Sudden change: newest month against the expectation from all earlier ones.
    last = good[-1]["month"]
    past = [o for o in obs if o[0] != last]
    if len(good) > WEAR_SUDDEN_MIN_MONTHS:
        th, cov = _regress([(y, x[:3], s) for _, y, x, s in past], (0.2, 0.2, CAL_BRINE_PRIOR))
        w = tot = var = 0.0
        for mth, y, x, s in obs:
            if mth != last or not any(o[2][:2] == x[:2] for o in past):
                continue
            x3 = x[:3]
            v = s ** 2 + sum(x3[i] * cov[i][j] * x3[j] for i in range(3) for j in range(3))
            w += 1 / v
            tot += (y - sum(a * b for a, b in zip(x3, th))) / v
        if w > 0:
            change, var = tot / w, 1 / w
            if abs(change) > max(WEAR_SUDDEN, WEAR_SUDDEN_SIGMAS * math.sqrt(var)):
                out["sudden"] = round(100 * change, 1)
                out["status"] = "check"
    if len(good) >= WEAR_MIN_MONTHS:
        th, cov = _regress([(y, x, s) for _, y, x, s in obs], (0.2, 0.2, 0.05, 0.2))
        years = obs[-1][2][3]
        err = math.sqrt(cov[3][3] * WEAR_INFLATION)
        out["drift_per_year"] = round(100 * th[3], 2)
        out["drift_total"] = round(100 * th[3] * years, 1)
        if out["status"] != "check":
            sure = th[3] > WEAR_SIGMAS * err
            total = th[3] * years
            out["status"] = ("check" if sure and total >= WEAR_CHECK
                             else "watch" if sure and total >= WEAR_MIN_DRIFT
                             else "normal")
    return out
