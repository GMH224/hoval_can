"""Calibration (v0.5.7): jumps, fit, correction rules, wear, files, nightly job.

All house loads here are synthetic; no recorded data of a real house.

    python3 tests/test_calibration.py     # exit code 0 == all pass
"""
from __future__ import annotations

import asyncio
import gzip
import json
import math
import os
import random
import sys
import tempfile
import types
from datetime import date, datetime, timedelta, timezone

import test_protocol as tp      # installs the Home Assistant stubs

from hoval_can import calibration as K, calibration_tracker as T, const
from hoval_can.calibration import Jump, Minute

_F: list[str] = []
T0 = 29_900_160                 # a UTC midnight, minutes


def check(label, cond, detail=""):
    print(f"  [{'OK' if cond else 'FAIL'}] {label}" + ("" if cond else f" — {detail}"))
    if not cond:
        _F.append(label)


def near(a, b, tol):
    return a is not None and abs(a - b) <= tol


def house(days, dev=(0.0, 0.0, 0.0), seed=1, noise=0.02, cooking=True, sun=0.0,
          t0=T0, brine=11.5, pump=0.05):
    """Synthetic minutes: 6 heating runs, 1 hot water run a day, base load,
    cooking, optional meter error in sunshine. dev = true deviations."""
    r = random.Random(seed)
    out, extra = [], 0.0
    for d in range(days):
        starts = sorted(r.sample(range(1, 11), 6))
        runs = [(s * 130 + r.randint(0, 25), r.randint(60, 95), 0) for s in starts]
        runs.append((5, 55, 1))
        fast = r.random() < 0.7
        for i in range(1440):
            on = water = 0
            speed = None
            for a, n, w in runs:
                if a <= i < a + n:
                    on, water = 1, w
                    speed = 45.0 if w else (70.0 if fast and i - a > n // 2 else 30.0)
            ref = 0.0
            if on:
                ref = 2.4 if water else 1.25 + 1.35 * (speed - 30) / 40
            solar = max(0.0, 9 * math.sin((i - 420) / 540 * math.pi)) if 420 < i < 960 else 0.0
            solar *= sun
            true = ref * (1 + (dev[2] if water else dev[0] + dev[1] * K.speed_share(speed)))
            if cooking and r.random() < 0.012:
                extra = r.choice([0.0, 0.0, 0.4, 1.8, 2.5])
            y = 0.5 + extra + (true if on else pump) + r.gauss(0, noise)
            if solar >= 2.0 and on:
                y -= 0.15 * ref
            out.append(Minute(t0 + d * 1440 + i, y, solar, ref, ref, on, water, speed, on,
                              35.0 if on else None, brine if on else None,
                              brine - 3 if on else None, 5.0, 0.0, 0.0 if on else pump, 0))
    return out


def test_jumps():
    print("== jumps ==")
    base = house(3, cooking=False, noise=0.0)
    js, lost, done = K.find_jumps(base, 0, False)
    check("starts, stops and speed changes are found",
          sum(j.kind == 0 for j in js) >= 34 and sum(j.kind == 1 for j in js) >= 6, len(js))
    check("a perfect model fits every jump exactly",
          all(abs(j.dy - j.heating - j.water) < 1e-9 for j in js))
    check("starts and stops have opposite signs",
          any(j.dy > 1 for j in js) and any(j.dy < -1 for j in js))
    check("brine and outdoor temperature are kept", all(j.brine == 11.5 and j.outdoor == 5.0 for j in js))
    check("the last minutes wait for the next night", done == base[-1].t - const.CAL_DONE_MARGIN)
    parts, last = [], 0
    for end in (1440, 1500, 2200, 2880, 4320):
        more, _, last = K.find_jumps(base[max(0, end - 2000):end], last, False)
        parts += more
    check("night by night gives the same jumps as all at once",
          [K.jump_to_list(j) for j in parts] == [K.jump_to_list(j) for j in js])

    # exactly one start at minute 60
    def one(**change):
        ms = [Minute(T0 + i, 0.5 + (1.3 if i >= 60 else 0.05), 0.0, 1.3 if i >= 60 else 0.0,
                     None, int(i >= 60), 0, 30.0 if i >= 60 else None, int(i >= 60),
                     pump=0.0 if i >= 60 else 0.05) for i in range(120)]
        for k, v in change.items():
            if k == "drop":
                ms = [m for m in ms if m.t - T0 not in v]
            else:
                for i, x in v.items():
                    setattr(ms[i], k, x)
        return ms
    js, lost, _ = K.find_jumps(one(), 0, True)
    check("pump running in the pause is taken into account",
          len(js) == 1 and near(js[0].dy, js[0].heating, 1e-9) and near(js[0].heating, 1.25, 1e-9))
    for label, ms, reason in (
        ("electric heater", one(heater={65: 4.2}), "electric_heater"),
        ("passive cooling", one(cooling={53: 1}), "passive_cooling"),
        ("restart of Home Assistant", one(drop=range(50, 57)), "gap"),
        ("lost connection", one(on=dict.fromkeys(range(53, 57))), "gap"),
        ("meter missing", one(house=dict.fromkeys(range(52, 58))), "meter_missing"),
        ("strong sun", one(solar=dict.fromkeys(range(40, 80), 4.0)), "strong_sun"),
        ("solar sensor unavailable", one(solar=dict.fromkeys(range(40, 80))), "solar_unknown"),
        ("start at high speed with an old polled speed",
         one(speed=dict.fromkeys(range(60, 120), 70.0), live=dict.fromkeys(range(60, 120), 0)),
         "speed_uncertain"),
    ):
        js, lost, _ = K.find_jumps(ms, 0, True)
        check(f"left out: {label}", not js and lost == {reason: 1}, (len(js), lost))
    check("weak sun is accepted",
          len(K.find_jumps(one(solar=dict.fromkeys(range(120), 1.5)), 0, True)[0]) == 1)
    check("without a solar sensor nothing is filtered",
          len(K.find_jumps(one(solar=dict.fromkeys(range(120))), 0, False)[0]) == 1)
    check("one missing minute does no harm",
          len(K.find_jumps(one(drop=[58]), 0, True)[0]) == 1)
    ms = one()
    for m in ms:
        m.live = 0
    ms2 = house(3, cooking=False, noise=0.0)
    for m in ms2:
        m.live = 0
    check("speed changes need the live speed",
          not any(j.kind == 1 for j in K.find_jumps(ms2, 0, False)[0]))
    check("nothing to do", K.find_jumps([], 77, True) == ([], {}, 77))


def test_near():
    print("== neighbouring changes (v0.5.8) ==")
    def m(i):
        on = 60 <= i < 200
        ref = 0.0 if not on else 1.25 if i < 73 else 2.4
        return Minute(T0 + i, 0.5 + ref, 0.0, ref, ref, int(on), 0,
                      (30.0 if i < 73 else 65.0) if on else None, int(on))
    ms = [m(i) for i in range(300)]
    js = K.find_jumps(ms, 0, False)[0]
    check("start with a speed change 13 minutes later: both used, both marked; stop not",
          [j.near for j in js] == [1, 1, 0] and abs(js[1].t - T0 - 73) <= 2,
          [(j.t - T0, j.near) for j in js])
    check("both changes are in the model step too",
          all(abs(j.dy - j.heating) < 1e-9 for j in js), [(j.dy, j.heating) for j in js])
    old = K.jump_to_list(js[0])[:9]
    check("jumps stored by v0.5.7 can be read", K.jump_from_list(old).near == 0)


def test_basis():
    print("== basis: formula and settings (v0.5.8) ==")
    mk = lambda **k: Minute(T0, 2.0, 0.0, **{**dict(ref=9.9, on=1, speed=40.0, t_gen=36.0), **k})
    f = const.MODEL_FORMULA
    m = mk(formula=f, source=16.5, brine_used=11.5)
    K.to_basis([m], 16.5, .04, True)
    check("same basis: the logged value stays", m.ref == 9.9)
    m = mk(formula=f, source=16.5, brine_used=9.5)
    K.to_basis([m], 14.0, .04, True)
    check("other source temperature: recalculated with the logged brine",
          near(m.ref, const.model_elec_kw(40, 36, 14.0 - 2.0), 1e-9) and m.source == 14.0)
    m = mk(formula=f, source=16.5, brine_used=9.5)
    K.to_basis([m], 16.5, .04, False)
    check("brine sensor removed: recalculated without it",
          near(m.ref, const.model_elec_kw(40, 36, 16.5), 1e-9))
    m = mk(formula=f + 1, source=16.5)
    K.to_basis([m], 16.5, .04, True)
    check("other formula: recalculated", near(m.ref, const.model_elec_kw(40, 36, 16.5), 1e-9))
    m = mk()
    K.to_basis([m], 16.5, .04, True)
    check("line of v0.5.7 stays as logged", m.ref == 9.9)
    m = Minute(T0, 0.5, 0.0, 0.0, 0.0, 0, pump=.05)
    K.to_basis([m], 16.5, .04, True)
    check("pause: present pump power", m.pump == .04 and m.ref == 0.0)
    ks = {K.basis_key(*a) for a in ((16.5, .04, True, True), (16.5, .05, True, True),
          (16.0, .04, True, True), (16.5, .04, False, True), (16.5, .04, True, False))}
    check("every setting changes the key", len(ks) == 5, ks)
    ms = months(20)
    for i, x in enumerate(ms):
        x["basis"] = "new" if i >= 15 else "old"
    w = K.wear_status(ms, "new")
    check("wear: months of another basis are not mixed in",
          w["months"] == 5 and w["months_other_basis"] == 15 and w["status"] == "learning", w)


def test_fit():
    print("== known deviations are found ==")
    worst = [0.0, 0.0, 0.0]
    inside = total = 0
    for seed, dev in enumerate(((0, 0, 0), (0.05, 0, -0.08), (-0.04, 0.08, 0.05), (0.03, -0.05, 0))):
        js, _, done = K.find_jumps(house(30, dev, seed=seed), 0, True)
        est = K.estimate(js, done)
        for i, (k, true) in enumerate(zip(K.KINDS, (dev[0], dev[0] + dev[1], dev[2]))):
            err = abs(est.value[k] - true)
            worst[i] = max(worst[i], err)
            inside += err <= 2.5 * est.error[k] + 0.001
            total += 1
    check("heating within 1 %", worst[0] < 0.01, worst)
    check("high speed within 2 %", worst[1] < 0.02, worst)
    check("hot water within 2.5 %", worst[2] < 0.025, worst)
    check("stated uncertainty is honest", inside >= total - 1, f"{inside}/{total}")

    ms = house(30, seed=8, sun=1.0)
    js, lost, _ = K.find_jumps(ms, 0, True)
    ok = K.estimate(js, ms[-1].t)
    check("jumps in strong sun are left out, the rest is right",
          lost["strong_sun"] > 50 and abs(ok.value["heating"]) < 0.005, (lost, ok.value))
    few, _, done = K.find_jumps(house(3, seed=2), 0, True)
    est = K.estimate(few, done)
    check("too few jumps: not shown", not any(est.usable(k) for k in K.KINDS), est.jumps)
    check("no jumps at all", K.estimate([], T0).value["heating"] is None)
    js, _, done = K.find_jumps(house(30, seed=3), 0, True)
    for j in js:
        j.speed = 0.0
    est = K.estimate(js, done)
    check("never at high speed: high speed not shown, heating shown",
          est.usable("heating") and not est.usable("high_speed"))
    old = [Jump(T0 - 70 * 1440 + i * 200, 0, 1.6, 1.25, 0, 0, .02) for i in range(60)]
    check("jumps older than the window do not count",
          K.estimate(js + old, done).value["heating"] == est.value["heating"])


def test_brine():
    print("== brine effect ==")
    js = K.find_jumps(house(30, seed=4), 0, True)[0]
    check("brine constant: nothing learned", K.brine_slope(js)["per_k"] is None)
    r = random.Random(4)
    many = []
    for i in range(500):
        b = r.uniform(7, 14)
        s = r.choice([-1.25, 1.25])
        many.append(Jump(T0 + i * 150, 0, s * (1.01 - 0.02 * (b - 11.5)) + r.gauss(0, .03),
                         s, 0.0, 0.0, 0.02, b))
    got = K.brine_slope(many)
    check("−2 % per K is found", near(got["per_k"], -0.02, 0.003), got)


def test_correction():
    print("== automatic correction ==")
    zero = K.no_correction()
    check("no correction = exactly 1.0",
          K.correction_factor(zero, False, 47.0) == 1.0 == K.correction_factor(zero, True, None))
    c = {"heating": 0.02, "high_speed": 0.06, "hot_water": -0.03}
    check("minimum, half and high speed",
          near(K.correction_factor(c, False, 30), 1.02, 1e-9)
          and near(K.correction_factor(c, False, 50), 1.04, 1e-9)
          and near(K.correction_factor(c, False, 70), 1.06, 1e-9))
    check("above the reference speed the total limit holds",
          K.correction_factor({"heating": -.05, "high_speed": .08, "hot_water": 0}, False, 100) <= 1.08)
    check("hot water has its own value", near(K.correction_factor(c, True, 70), 0.97, 1e-9))

    js, _, t = K.find_jumps(house(60, (0.035, 0.05, -0.04), seed=5), 0, True)
    est = K.estimate(js, t)
    now, path = zero, []
    for _ in range(9):
        now, why = K.next_correction(js, t, now, est)
        path.append(now)
    check("first step is one point at most",
          path[0] == {"heating": 0.01, "high_speed": 0.01, "hot_water": -0.01}, path[0])
    check("steps never exceed one point",
          all(abs(b[k] - a[k]) <= 0.01 + 1e-12 for a, b in zip([zero] + path, path) for k in K.KINDS))
    check("ends at the true deviation",
          near(now["heating"], 0.035, 0.01) and near(now["hot_water"], -0.04, 0.02), now)
    check("high speed stops at its limit", now["high_speed"] <= 0.08 and why["high_speed"] in ("limit_reached", "updated", "not_better_on_unseen_days"), (now, why))
    js, _, t = K.find_jumps(house(60, (0.20, 0.0, 0.0), seed=6), 0, True)
    now = zero
    for _ in range(12):
        now, why = K.next_correction(js, t, now, K.estimate(js, t))
    check("a wild deviation ends at 5 % and is reported",
          now["heating"] == 0.05 and why["heating"] == "limit_reached", (now, why))
    js, _, t = K.find_jumps(house(4, (0.04, 0, 0), seed=7), 0, True)
    new, why = K.next_correction(js, t, zero, K.estimate(js, t))
    check("little data: value stays", new == zero and why["heating"] == "not_enough_data", why)
    r = random.Random(3)
    noisy = [Jump(T0 + i * 200, 0, r.choice([-1, 1]) * 1.25 + r.gauss(0, .5), 1.25, 0, 0, .6) for i in range(100)]
    new, why = K.next_correction(noisy, noisy[-1].t, zero, K.estimate(noisy, noisy[-1].t))
    check("uncertain: value stays", new["heating"] == 0.0 and why["heating"] == "too_uncertain", why)
    moved = 0
    for seed in range(20, 26):
        js, _, t = K.find_jumps(house(60, seed=seed), 0, True)
        new, _ = K.next_correction(js, t, zero, K.estimate(js, t))
        moved = max(moved, *(abs(v) for v in new.values()))
    check("healthy data: no change above 0.7 points invented", moved < 0.007, moved)


def months(n, wear=0.0, sudden=0.0, at=99, seed=0, brine_slope=-0.024):
    r = random.Random(seed)
    out, e = [], 0.0
    for i in range(n):
        mon = (i + 0) % 12
        b = 11.8 + 2.2 * math.cos(2 * math.pi * (mon - 7.5) / 12) + r.gauss(0, .3)
        e = .5 * e + r.gauss(0, .006)
        y = wear * i / 12 + (sudden if i >= at else 0) + brine_slope * (b - 11.5) + e
        rec = {"month": f"{2027 + i // 12}-{mon + 1:02d}", "days_covered": 29.0, "values": {},
               "month_only": {"hot_water": {"value": y + .007 + r.gauss(0, .015), "error": .015, "brine": b}}}
        if not 5 <= mon <= 8:
            rec["month_only"]["heating"] = {"value": y + r.gauss(0, .0035), "error": .0035, "brine": b}
        out.append(rec)
    return out


def test_wear():
    print("== wear ==")
    check("no month: learning", K.wear_status([])["status"] == "learning")
    w = K.wear_status(months(14))
    check("14 months: still learning", w["status"] == "learning" and w["months"] == 14)
    false = sum(any(K.wear_status(months(n, seed=s))["status"] in ("watch", "check")
                    for n in range(15, 61, 3)) for s in range(60))
    check("healthy, 5 years: at most 5 % false alarms", false <= 3, f"{false}/60")
    found = sum(any(K.wear_status(months(n, wear=.025, seed=s))["status"] in ("watch", "check")
                    for n in range(15, 31)) for s in range(40))
    check("2.5 % a year is found within 2.5 years", found >= 36, f"{found}/40")
    hit = sum(any(K.wear_status(months(n, sudden=.10, at=8, seed=s))["sudden"] is not None
                  for n in (9, 10)) for s in range(40))
    check("sudden 10 %: noticed within two months while learning", hit >= 32, f"{hit}/40")
    early = sum(K.wear_status(months(n, seed=s))["sudden"] is not None
                for s in range(60) for n in range(4, 15))
    check("sudden change: under 1 % false notices per month", early <= 6, f"{early}/660")
    check("fewer than three earlier months: no notice",
          K.wear_status(months(3, sudden=.2, at=2))["sudden"] is None)
    bad = months(20)
    for m in bad[:10]:
        m["days_covered"] = 5.0
    check("incomplete months are not counted", K.wear_status(bad)["months"] == 10)
    ms = house(40, (0.02, 0, 0), seed=9)
    js = K.find_jumps(ms, 0, True)[0]
    rec = K.month_record("2026-11", js, T0 + 5 * 1440, T0 + 35 * 1440, 30.0)
    check("month record: values in percent, own jumps for wear",
          near(rec["values"]["deviation_heating"], 2.0, 1.0)
          and rec["month_only"]["heating"]["brine"] == 11.5
          and rec["month_only"]["heating"]["jumps"] < rec["jumps"]["heating"], rec)
    json.dumps(rec)


def test_files():
    print("== minute log ==")
    folder = os.path.join(tempfile.mkdtemp(), "log")
    f = T.MinuteFiles(folder)
    ms = house(3, seed=2)
    for i in range(0, len(ms), 10):
        f.append_minutes(ms[i:i + 10])
    day0 = datetime.fromtimestamp(T0 * 60, timezone.utc).date()
    check("one file per day", sorted(os.listdir(folder)) ==
          [f"minutes_{day0 + timedelta(days=i)}.csv" for i in range(3)], os.listdir(folder))
    back = f.load(T0, day0 + timedelta(days=2))
    check("everything can be read back", len(back) == len(ms) and all(
        near(a.house, b.house, 6e-4) and a.on == b.on and a.speed == b.speed and a.pump == b.pump
        and (a.brine_in is None) == (b.brine_in is None) for a, b in zip(ms, back)))
    same = lambda a, b: len(a) == len(b) and all(
        x.t == y.t and near(x.dy, y.dy, 2e-3) for x, y in zip(a, b))
    check("jumps from the file equal jumps from memory",
          same(K.find_jumps(ms, 0, True)[0], K.find_jumps(back, 0, True)[0]))
    f.tidy(day0 + timedelta(days=2), 400)
    names = sorted(os.listdir(folder))
    check("finished days are compressed, yesterday and today stay open",
          names[0].endswith(".csv.gz") and [n.endswith(".gz") for n in names] == [True, False, False], names)
    check("compressed days are read too", len(f.load(T0, day0 + timedelta(days=2))) == len(ms))
    f.append_minutes([Minute(T0 + 5, 9.0)])
    f.tidy(day0 + timedelta(days=2), 400)
    got = f.load(T0, day0)
    check("late line of a compressed day is merged", len(got) == 1440 and got[5].house == 9.0)
    size = os.path.getsize(os.path.join(folder, names[0]))
    check("under 40 kB a day", size < 40_000, size)
    path = os.path.join(folder, f"minutes_{day0 + timedelta(days=2)}.csv")
    with open(path, "a") as fh:
        fh.write("29903039,1.2,")                      # power failure in the middle
    f.append_minutes([Minute(T0 + 3 * 1440 - 1, 7.0)])
    got = f.load(T0 + 2 * 1440, day0 + timedelta(days=2))
    check("cut line is skipped, the next one is intact", got[-1].house == 7.0 and len(got) == 1440)
    with open(os.path.join(folder, names[0]), "wb") as fh:
        fh.write(b"\x1f\x8bbroken")
    check("damaged file does not stop the start", len(f.load(T0, day0 + timedelta(days=2))) == 2880)
    open(os.path.join(folder, "notes.txt"), "w").close()
    f.append_jumps([Jump(T0, 0, 1.3, 1.25, 0.0, 0.0, 0.02)])
    f.append_jumps([Jump(T0 + 9, 0, 1.3, 1.25, 0.0, 0.0, 0.02)])
    f.tidy(day0 + timedelta(days=500), 400)
    check("old days are deleted, jumps and foreign files stay",
          sorted(os.listdir(folder)) == ["jumps.csv", "notes.txt"], os.listdir(folder))
    check("jump file: one header, one line each",
          len(open(os.path.join(folder, "jumps.csv")).read().splitlines()) == 3)
    check("bad values are refused",
          K.minute_from_row(("t", "house"), "5,nan") is None
          and K.minute_from_row(("t", "house"), "x,1") is None
          and K.jump_from_list([1, 2]) is None and K.jump_from_list(None) is None)
    check("columns of a later version are ignored",
          K.minute_from_row(("t", "new", "house"), "5,1,2").house == 2.0)


# ── Tracker ───────────────────────────────────────────────────────────────
class Hass:
    def __init__(self, folder):
        self.config = types.SimpleNamespace(components=set(), path=lambda *p: os.path.join(folder, *p))
        self.config_entries = types.SimpleNamespace(async_entries=lambda d: [])
        self.bus = types.SimpleNamespace(async_listen_once=lambda e, a: (lambda: None))
        self.values = {}
        self.states = types.SimpleNamespace(get=self.values.get)

    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


def state(value, unit="W", age=0.0):
    return types.SimpleNamespace(
        state=str(value), attributes={"unit_of_measurement": unit},
        last_reported=datetime.now(timezone.utc) - timedelta(seconds=age))


def tracker(folder, **options):
    opts = {const.CONF_HOUSE_ENTITY: "sensor.h", const.CONF_SOLAR_ENTITY: "sensor.s",
            const.CONF_HEATING_PUMP_POWER: 50.0, **options}
    co = tp._co_with_options(opts)
    co.hass = Hass(folder)
    entry = co._entry
    entry.async_create_background_task = lambda hass, coro, name: coro.close()
    tr = T.CalibrationTracker(co.hass, entry, co)
    co.calibration_tracker = tr
    return co, tr


def test_sample():
    print("== one minute ==")
    folder = tempfile.mkdtemp()
    co, tr = tracker(folder)
    v = co.hass.values
    v["sensor.h"], v["sensor.s"] = state(2345), state(1.5, "kW", age=50_000)
    m = tr._sample(T0)
    check("house in kW, solar in kW without age limit", m.house == 2.345 and m.solar == 1.5)
    check("disconnected: heat pump unknown", m.on is None and m.ref is None)
    co._set_connected(True)
    co._update_dp(const.DP_HEAT_GEN, 35.0)
    co._update_dp(const.DP_STATUS_HC, 1)
    co._update_dp(const.DP_HP_POWER, 0)
    m = tr._sample(T0)
    check("pause: off, pump listed separately", m.on == 0 and m.ref == 0.0 and m.pump == 0.05)
    co._update_dp(const.DP_HP_POWER, 44)
    m = tr._sample(T0)
    check("running: model power, live speed",
          m.on == 1 and m.ref == co.heat_pump_total_kw > 1 and m.speed == 44 and m.live == 1 and m.pump == 0.0)
    for label, s in (("negative", state(-300)), ("unavailable", state("unavailable")),
                     ("silent for 11 minutes", state(500, age=660)), ("wrong unit", state(5, "kWh")),
                     ("implausible", state(80_000)), ("missing", None)):
        v["sensor.h"] = s
        check(f"meter {label}: not used", tr._sample(T0).house is None)
    v["sensor.s"] = state(-3)
    check("small negative solar at night counts as 0", tr._sample(T0).solar == 0.0)

    a = T.MinuteMean()
    a.update(1.0, 0.0); a.update(3.0, 40.0)
    check("house load is averaged over the minute", near(a.take(3.0, 60.0), 100 / 60, 1e-9))
    check("steady load", a.take(3.0, 120.0) == 3.0)
    a.update(None, 125.0); a.update(2.0, 130.0)
    check("short dropout is left out of the average", near(a.take(2.0, 180.0), (15 + 100) / 55, 1e-9))
    a.update(None, 185.0); a.update(2.0, 239.0)
    check("mostly missing: present reading", a.take(2.0, 240.0) == 2.0)
    check("sensor failed: no value", a.take(None, 300.0) is None)

    ref = co.heat_pump_total_kw
    check("watch mode: factor exactly 1", co.calibration_factor == 1.0)
    tr.correction = {"heating": .03, "high_speed": .03, "hot_water": -.02}
    check("watch mode ignores any stored correction", co.heat_pump_total_kw == ref)
    cop = co.cop
    tr.auto = True
    check("switched on: power up 3 %, COP down",
          near(co.heat_pump_total_kw, ref * 1.03, 1e-9) and co.cop < cop)
    check("reference is never corrected", co.heat_pump_reference_kw == ref)
    m = tr._sample(T0)
    check("log keeps both values", m.ref == ref and near(m.used, ref * 1.03, 1e-9))
    co._update_dp(const.DP_HP_POWER, 0)
    check("off stays 0", co.heat_pump_total_kw == 0.0)


def _run(folder, days, dev, auto, start, notes, restart=False):
    """Feed synthetic minutes through the real tracker, night by night."""
    async def go():
        co, tr = tracker(folder, **{const.CONF_AUTO_CORRECTION: auto})
        T.dt_util.utcnow = lambda: datetime.fromtimestamp(start * 60, timezone.utc)
        tr._notify = lambda key, title, text: notes.append(key)
        await tr.async_start()
        ms = iter(house(days, dev, seed=11, t0=start))
        cur = [None]
        tr._sample = lambda t: cur[0]
        for m in ms:
            cur[0] = m
            now = datetime.fromtimestamp(m.t * 60 + 30, timezone.utc)
            T.dt_util.utcnow = lambda now=now: now
            tr._tick(now)
            if len(tr._unsaved) >= 10:
                await tr._async_flush()
            local = now.astimezone(tp._TZ)
            if local.hour == 23 and local.minute == 0:
                await tr._async_night(local)
            if restart and m.t == start + 9 * 1440 + 700:
                await tr.async_stop()
                co, tr = tracker(folder, **{const.CONF_AUTO_CORRECTION: auto})
                tr._notify = lambda key, title, text: notes.append(key)
                await tr.async_start()
                tr._sample = lambda t: cur[0]
        await tr.async_stop()
        return co, tr
    real = T.dt_util.utcnow
    try:
        return asyncio.run(go())
    finally:
        T.dt_util.utcnow = real


def test_nights():
    print("== 70 nights through the tracker ==")
    start = int(datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp() // 60)
    tp._sent().clear() if hasattr(tp, "_sent") else None
    folder, notes = tempfile.mkdtemp(), []
    tp._FakeStore._backing.clear()
    co, tr = _run(folder, 70, (0.03, 0.02, 0.0), False, start, notes, restart=True)
    check("December, January and February are closed",
          [m["month"] for m in tr.months] == ["2026-12", "2027-01", "2027-02"], [m["month"] for m in tr.months])
    check("December had too little data: no value",
          all(v is None for v in tr.months[0]["values"].values()), tr.months[0]["values"])
    jan = tr.months[1]
    check("January: heating found", near(jan["values"]["deviation_heating"], 3.0, 1.0), jan["values"])
    check("January: high speed found", near(jan["values"]["deviation_high_speed"], 5.0, 2.0), jan["values"])
    check("January: 31 days covered", near(jan["days_covered"], 31, 0.2), jan["days_covered"])
    check("watch mode never corrects", tr.correction == K.no_correction() and co.calibration_factor == 1.0)
    whole = K.find_jumps(house(70, (0.03, 0.02, 0.0), seed=11, t0=start), 0, True)[0]
    times = [j.t for j in tr.jumps]
    check("a restart loses and repeats nothing",
          times == [j.t for j in whole if j.t <= tr.done] and len(set(times)) == len(times),
          (len(times), len(whole)))
    check("wear still learning, no notice", tr.wear["status"] == "learning" and not notes, notes)
    log = tr._files.folder
    names = os.listdir(log)
    check("log complete: 70 days plus jumps",
          sum(n.startswith("minutes_") for n in names) >= 70 and "jumps.csv" in names, len(names))
    snap = tr.snapshot()
    json.dumps(snap)
    check("diagnostics hold results but no load profile",
          snap["mode"] == "watching" and "minutes" not in snap and snap["minutes_in_memory"] > 0)
    stored = json.loads(json.dumps(tr._to_store()))
    co2, tr2 = tracker(tempfile.mkdtemp())
    tr2._from_store(stored)
    check("store round trip", json.loads(json.dumps(tr2._to_store())) == stored)
    co3, tr3 = tracker(tempfile.mkdtemp())
    tr3._from_store({"jumps": [1, None, [2]], "months": [5, {"month": 3}],
                     "correction": {"heating": 9.0, "hot_water": "x"}})
    check("damaged store is tolerated, absurd correction refused",
          tr3.jumps == [] and tr3.months == [] and tr3.correction == K.no_correction())

    tp._FakeStore._backing.clear()
    folder = tempfile.mkdtemp()
    co, tr = _run(folder, 70, (0.03, 0.02, 0.0), True, start, notes)
    check("correction on: two closed months, at most two points",
          0.009 < tr.correction["heating"] <= 0.02 and tr.correction["high_speed"] <= 0.02, tr.correction)
    check("reported deviation still refers to the reference",
          near(tr.months[-1]["values"]["deviation_heating"], 3.0, 1.0), tr.months[-1]["values"])

    async def off():
        c, t = tracker(folder)
        await t.async_start()
        return c, t
    _, t = asyncio.run(off())
    check("switched off: correction gone, results kept",
          t.correction == K.no_correction() and len(t.months) == 3)
    tp._FakeStore._backing.clear()
    co, tr = _run(tempfile.mkdtemp(), 5, (0, 0, 0), False, start, [])
    tr.log_on = False


def test_recalculate():
    print("== recalculation after an update or a setting change (v0.5.8) ==")
    start = int(datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp() // 60)
    folder = tempfile.mkdtemp()
    log = os.path.join(folder, const.CAL_LOG_DIR, "test_entry")
    probe = tracker(folder)[1]
    log = probe._files.folder
    os.makedirs(log)
    # Files exactly as v0.5.7 wrote them: 16 columns, pump logged as 50 W
    # although the house really has a 40 W pump.
    old = [n for n in K.MINUTE_FIELDS][:16]
    ms = house(45, (0.0, 0.0, 0.0), seed=21, t0=start, pump=0.04)
    by = {}
    for m in ms:
        if m.pump:
            m.pump = 0.05
        by.setdefault((m.t - start) // 1440, []).append(m)
    for d, rows in by.items():
        day = date(2026, 12, 28) + timedelta(days=d)
        text = "\n".join([",".join(old)] + [",".join(K.minute_to_row(m).split(",")[:16]) for m in rows]) + "\n"
        if d < 43:
            with gzip.open(os.path.join(log, f"minutes_{day}.csv.gz"), "wt") as fh:
                fh.write(text)
        else:
            open(os.path.join(log, f"minutes_{day}.csv"), "w").write(text)
    open(os.path.join(log, "jumps.csv"), "w").write("old file\n")
    wrong = K.find_jumps(ms, 0, True)[0]
    end = ms[-1].t
    rec = K.month_record("2027-01", wrong, T._month_start("2027-01", tp._TZ), T._month_start("2027-02", tp._TZ), 31)
    stored = {"jumps": [K.jump_to_list(j)[:9] for j in wrong], "done": end - 16, "month": "2027-02",
              "covered": {"2027-02": 14000}, "months": [rec], "last_run": "x"}

    async def go():
        real = T.dt_util.utcnow
        T.dt_util.utcnow = lambda: datetime.fromtimestamp((end + 2) * 60, timezone.utc)
        try:
            tp._FakeStore._backing.clear()
            co, tr = tracker(folder, **{const.CONF_HEATING_PUMP_POWER: 40.0,
                                        const.CONF_BRINE_ENTITY: "sensor.b"})
            tasks = []
            tr._entry.async_create_background_task = lambda h, c, n: tasks.append((n, c))
            tr._store.async_load = lambda: _ret(stored)
            await tr.async_start()
            check("update of v0.5.7 data starts a recalculation",
                  [n for n, _ in tasks] == ["hoval_can recalculation"], tasks)
            check("minutes in memory already use 40 W", {m.pump for m in tr.minutes if m.pump} == {0.04})
            n_before = len(tr.jumps)
            await tasks[0][1]
            return co, tr, n_before, tasks
        finally:
            T.dt_util.utcnow = real
    co, tr, n, tasks = asyncio.run(go())
    a, b = K.estimate(wrong, end).value["heating"], tr.estimate.value["heating"]
    check("50 W instead of 40 W was a deviation of nearly 1 point, now gone",
          a > 0.004 and abs(b) < 0.004 and a - b > 0.005, (a, b))
    check("no jump lost", abs(len(tr.jumps) - n) <= 2, (n, len(tr.jumps)))
    check("closed month recalculated with the new basis",
          tr.months[0]["basis"] == tr.now_basis == tr.basis
          and tr.months[0]["month_only"]["heating"]["value"] < rec["month_only"]["heating"]["value"] - 0.004)
    names = sorted(os.listdir(log))
    check("old jump file kept, new one written",
          sum(x.startswith("jumps_until_") for x in names) == 1 and "jumps.csv" in names, names[:3])
    check("recalculated once only", asyncio.run(_again(tr)) is None and tr.recalculated is not None)

    # New columns go into an old file as a block with its own header.
    day = date(2026, 12, 28) + timedelta(days=44)
    m = Minute(end + 1, 1.0, flow=35.5, heat_total=50000, formula=1)
    tr._files._checked.clear()
    tr._files._append(tr._files._path(day), T._HEADER, [K.minute_to_row(m)])
    tr._files._append(tr._files._path(day), T._HEADER, [K.minute_to_row(Minute(end + 2, 1.1, starts=7))])
    text = open(tr._files._path(day)).read()
    got = tr._files.load(end - 5, day)
    check("old and new lines of one day are both read",
          text.count("t,house") == 2 and got[-2].flow == 35.5 and got[-2].heat_total == 50000
          and got[-1].starts == 7 and got[-3].house is not None and got[-3].flow is None, len(got))

    # Without a log nothing old is mixed in.
    async def nolog():
        tp._FakeStore._backing.clear()
        co, t2 = tracker(tempfile.mkdtemp())
        t2._from_store(stored)
        await t2._async_recalculate()
        return t2
    t2 = asyncio.run(nolog())
    check("no minute log: old jumps are dropped, the month is kept but not used for wear",
          t2.jumps == [] and len(t2.months) == 1 and t2.wear["months"] == 0
          and t2.wear["months_other_basis"] == 1)


async def _ret(x):
    return x


async def _again(tr):
    before = tr.recalculated
    await tr._async_recalculate()
    assert tr.recalculated == before


def test_events():
    print("== sudden changes are kept (v0.5.8) ==")
    async def go():
        tp._FakeStore._backing.clear()
        co, tr = tracker(tempfile.mkdtemp())
        said = []
        tr._notify = lambda k, title, text: said.append(k)
        tr.basis = tr.now_basis
        ms = months(6, seed=3)
        for i, m in enumerate(ms):
            m["basis"] = tr.now_basis
        tr.months, tr.month = ms, "2027-07"
        tr.wear = K.wear_status(ms, tr.now_basis)
        real = K.month_record
        val = [0.12]
        def rec(month, *a):
            r = months(1)[0]
            r["month"] = month
            r["month_only"] = {k: {"value": val[0], "error": .004, "brine": 11.5} for k in ("heating", "hot_water")}
            return r
        K.month_record = rec
        try:
            for mon in range(8, 13):
                tr.covered = {f"2027-{mon - 1:02d}": 40000}
                await tr._async_night(datetime(2027, mon, 1, 22, 1, tzinfo=timezone.utc))
        finally:
            K.month_record = real
        return tr, said
    tr, said = asyncio.run(go())
    check("event stored with month, size, direction and basis",
          tr.events and tr.events[0]["month"] == "2027-07" and tr.events[0]["change_pct"] > 8
          and tr.events[0]["basis"] == tr.now_basis, tr.events)
    check("later the status calms down, the event stays",
          tr.wear["sudden"] is None and len(tr.events) >= 1, (tr.wear, len(tr.events)))
    check("one message", said.count("sudden") == 1, said)
    t2 = tracker(tempfile.mkdtemp())[1]
    t2._from_store(json.loads(json.dumps(tr._to_store())))
    check("event survives a restart", t2.events == tr.events)


def test_health_values():
    print("== extra log values (v0.5.8) ==")
    co, tr = tracker(tempfile.mkdtemp())
    co._set_connected(True)
    co._handle_frame(tp._frame(0x42, 0x0A01, 29050, bytes.fromhex("0000c350"))[2:-2])
    co._handle_frame(tp._frame(0x42, 0x3CFE, 22, bytes.fromhex("002a"))[2:-2])
    for d, v in ((const.DP_HEAT_GEN, 36.0), (const.DP_FLOW_TEMP, 35.5), (const.DP_RETURN_TEMP, 33.0),
                 (const.DP_THERMAL_POWER, 6.2), (const.DP_WEZ_ELEC_TOTAL, 12.5),
                 (const.DP_WEZ_CYCLES, 8000), (const.DP_STATUS_HC, 1), (const.DP_STATUS_WW, 0),
                 (const.DP_DHW_ACTUAL, 48.7), (const.DP_HP_POWER, 40)):
        co._update_dp(d, v)
    m = tr._sample(T0)
    check("supply, return, heat, tank", (m.flow, m.ret, m.heat, m.tank) == (35.5, 33.0, 6.2, 48.7))
    check("counters", (m.elec_total, m.starts, m.heat_total) == (12500, 8000, 50000), m)
    check("pump speed raw, unknown hours stay empty", m.pump_speed == 42 and m.hours is None)
    check("basis of the line", m.formula == const.MODEL_FORMULA and m.source == co.source_temp_c)
    back = K.minute_from_row(K.MINUTE_FIELDS, K.minute_to_row(m))
    check("complete line survives the file", back.heat_total == 50000 and back.heat_age == 0
          and back.hc == 1 and near(back.ref, m.ref, 6e-4))
    tr._add_health_values(e := Minute(T0))
    co2, tr2 = tracker(tempfile.mkdtemp())
    m2 = tr2._sample(T0)
    check("nothing received yet: empty, no error", m2.heat is None and m2.starts is None)


def test_robust():
    print("== failures ==")
    async def go():
        co, tr = tracker(tempfile.mkdtemp())
        tp._FakeStore._backing.clear()
        await tr.async_start()
        tr.minutes = house(1)
        def broken(*a):
            raise RuntimeError("x")
        real, K.find_jumps = K.find_jumps, broken
        import logging
        logging.disable(logging.CRITICAL)
        try:
            await tr._async_night(datetime.now(timezone.utc))
        finally:
            K.find_jumps = real
            logging.disable(logging.NOTSET)
        check("a failed night does not stop anything", not tr._lock.locked())
        def full(batch):
            raise OSError("disk full")
        keep, tr._files.append_minutes = tr._files.append_minutes, full
        logging.disable(logging.CRITICAL)
        tr._unsaved = [Minute(T0, 1.0)]
        await tr._async_flush()
        logging.disable(logging.NOTSET)
        check("disk full: minutes are kept for the next try", len(tr._unsaved) == 1)
        tr._files.append_minutes = keep
        await tr._async_flush()
        check("then written", tr._unsaved == [])
        async def never(*a):
            await asyncio.sleep(9)
        job, co.hass.async_add_executor_job = co.hass.async_add_executor_job, never
        tr._unsaved = [Minute(T0 + 1, 1.0)]
        task = asyncio.ensure_future(tr._async_flush())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        co.hass.async_add_executor_job = job
        check("cancelled while writing (shutdown): nothing is lost",
              len(tr._unsaved) == 1 and not tr._file_lock.locked())
        n = len(tr.minutes)
        tr._tick(datetime.fromtimestamp((tr.minutes[-1].t - 5) * 60, timezone.utc))
        check("clock moved back is ignored", len(tr.minutes) == n)
        await tr.async_stop()
    asyncio.run(go())


def main() -> int:
    for t in (test_jumps, test_near, test_basis, test_fit, test_brine, test_correction, test_wear,
              test_files, test_sample, test_nights, test_recalculate, test_events,
              test_health_values, test_robust):
        t()
    print()
    print("RESULT: " + (f"{len(_F)} FAILED\n  - " + "\n  - ".join(_F) if _F else "ALL PASS"))
    return 1 if _F else 0


if __name__ == "__main__":
    sys.exit(main())
