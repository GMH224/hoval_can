"""Monthly figures (v0.5.6): sums, month change, minimum data, statistics rows.

    python3 tests/test_monthly.py         # exit code 0 == all pass
"""
from __future__ import annotations

import asyncio
import sys
import types
from datetime import date, datetime, timedelta, timezone

import test_protocol as tp      # installs the Home Assistant stubs

from hoval_can import const, monthly as M
from hoval_can.monthly import FIGURES, MonthlyModel, MonthlyTracker, Sample, last_hour_of

_F: list[str] = []


def check(label, cond, detail=""):
    print(f"  [{'OK' if cond else 'FAIL'}] {label}" + ("" if cond else f" — {detail}"))
    if not cond:
        _F.append(label)


def near(a, b, tol=0.006):
    return a is not None and abs(a - b) <= tol


def feed(model, month, minutes, **kw):
    kw.setdefault("known", True)
    out = None
    for _ in range(minutes):
        out = model.add_sample(Sample(month=month, **kw), 60.0) or out
    return out


DAY = 1440


def test_model():
    print("== sums and COP definitions ==")
    m = MonthlyModel()
    feed(m, "2027-01", 12 * DAY, hp_elec_kw=1.25, hp_heat_kw=6.25, aux_kw=0.024,
         modulation=30.0, brine_in_c=11.0, brine_out_c=8.0)
    feed(m, "2027-01", 1 * DAY, hp_elec_kw=2.5, hp_heat_kw=7.5, hot_water=True,
         aux_kw=0.024, modulation=60.0, brine_in_c=10.0, brine_out_c=5.0)
    feed(m, "2027-01", 120, heater_kw=4.0, aux_kw=0.024)
    feed(m, "2027-01", 14 * DAY, aux_kw=0.064)
    check("nothing closed during the month", m.last is None)
    rec = m.add_sample(Sample(month="2027-02", known=True), 60.0)
    v = rec["values"]
    sh_e, sh_h = 1.25 * 288, 6.25 * 288
    hw_e, hw_h = 2.5 * 24, 7.5 * 24
    aux = 0.024 * (13 * 24 + 2) + 0.064 * 14 * 24
    check("closed record carries the old month", rec["month"] == "2027-01" and m.last is rec)
    check("COP heating", near(v["cop_heating"], 5.0))
    check("COP hot water", near(v["cop_hot_water"], 3.0))
    check("COP total is heat/electricity, not a mean of COPs",
          near(v["cop_total"], (sh_h + hw_h) / (sh_e + hw_e)) and v["cop_total"] > 4.5)
    check("COP with heater adds heater, standby and pump in pauses",
          near(v["cop_total_with_heater"], (sh_h + hw_h + 8) / (sh_e + hw_e + 8 + aux)),
          v["cop_total_with_heater"])
    check("with heater is lower", v["cop_total_with_heater"] < v["cop_total"])
    check("brine in: time-weighted", near(v["brine_in"], (11 * 12 + 10) / 13))
    check("brine out: time-weighted", near(v["brine_out"], (8 * 12 + 5) / 13))
    check("difference only at low compressor speed", near(v["brine_difference"], 3.0))
    check("new month starts empty", m.open.month == "2027-02" and m.open.sh_elec == 0.0)

    print("== no value instead of a wrong one ==")
    m = MonthlyModel()
    feed(m, "2026-12", 5 * DAY, hp_elec_kw=1.2, hp_heat_kw=6.0, modulation=30.0,
         brine_in_c=11.4, brine_out_c=8.2)
    sofar = m.open.values(final=False)
    check("month so far is visible", near(sofar["cop_heating"], 5.0) and near(sofar["brine_in"], 11.4))
    rec = feed(m, "2027-01", 1)
    check("fewer than 20 days: all figures None", all(x is None for x in rec["values"].values()))
    m = MonthlyModel()
    feed(m, "2027-07", 25 * DAY, aux_kw=0.024)
    feed(m, "2027-07", 12 * 60, hp_elec_kw=2.4, hp_heat_kw=7.2, hot_water=True,
         modulation=50.0, brine_in_c=15.0, brine_out_c=11.0)
    v = feed(m, "2027-08", 1)["values"]
    check("summer: COP heating None, hot water present",
          v["cop_heating"] is None and near(v["cop_hot_water"], 3.0))
    check("summer: brine present, difference None (never low speed)",
          near(v["brine_in"], 15.0) and v["brine_difference"] is None)
    m = MonthlyModel()
    feed(m, "2027-03", 25 * DAY, aux_kw=0.024)
    feed(m, "2027-03", 290, hp_elec_kw=1.2, hp_heat_kw=6.0, modulation=30, brine_in_c=9.0)
    v = feed(m, "2027-04", 1)["values"]
    check("brine under 5 h: None", v["brine_in"] is None and v["brine_out"] is None)
    m = MonthlyModel()
    feed(m, "2027-03", 25 * DAY, known=False, hp_elec_kw=1.0)
    check("disconnected time is not covered", m.open.covered_s == 0.0 and m.open.sh_elec == 0.0)
    feed(m, "2027-03", 60, hp_elec_kw=1.0, hp_heat_kw=None)
    check("unknown heat: electricity left out too", m.open.sh_elec == 0.0)

    print("== month change and robustness ==")
    m = MonthlyModel(); feed(m, "2027-05", 10)
    m.add_sample(Sample(month="2027-05", known=True), 90000.0)
    check("a long gap counts as 3 minutes at most", m.open.covered_s == 600 + 180)
    check("clock moved back is ignored",
          m.add_sample(Sample(month="2027-04", known=True), 60.0) is None and m.open.month == "2027-05")
    rec = m.add_sample(Sample(month="2027-08", known=True), 60.0)
    check("HA off for months: old month still closed once", rec["month"] == "2027-05" and len(m.closed) == 1)
    n = MonthlyModel.from_dict(m.to_dict())
    check("round trip", n.to_dict() == m.to_dict())
    check("damaged store is tolerated",
          MonthlyModel.from_dict({"open": {"month": 5}, "closed": [1, {"month": "x"}]}).closed == [])
    tz = tp._TZ
    for month, exp in (("2027-01", "2027-01-31T23:00:00+01:00"), ("2026-12", "2026-12-31T23:00:00+01:00"),
                       ("2028-02", "2028-02-29T23:00:00+01:00"), ("2027-07", "2027-07-31T23:00:00+02:00")):
        check(f"{month} is dated {exp}", last_hour_of(month, tz).isoformat() == exp)


def _hass(components=("recorder",)):
    return types.SimpleNamespace(
        config=types.SimpleNamespace(components=set(components)),
        config_entries=types.SimpleNamespace(async_entries=lambda d: []),
        states=types.SimpleNamespace(get=lambda e: None))


def test_tracker():
    print("== tracker: sampling, statistics, storage ==")
    rows = []
    tp._mod("homeassistant.components.recorder")
    tp._mod("homeassistant.components.recorder.models",
            StatisticMeanType=types.SimpleNamespace(ARITHMETIC=1))
    tp._mod("homeassistant.components.recorder.statistics",
            async_add_external_statistics=lambda h, meta, st: rows.append((meta, list(st))))
    mono = [1000.0]
    M.time = types.SimpleNamespace(monotonic=lambda: mono[0])

    co = tp._co_with_options({
        const.CONF_HEATER_POWER: 4.2, const.CONF_BRINE_PUMP_POWER: 40.0,
        const.CONF_HEATING_PUMP_POWER: 40.0, const.CONF_STANDBY_POWER: 24.0,
        const.CONF_BRINE_ENTITY: "sensor.in", const.CONF_BRINE_OUT_ENTITY: "sensor.out"})
    vals = {"sensor.in": "11.4", "sensor.out": "8.2"}

    class St:
        attributes = {"unit_of_measurement": "°C"}
        last_reported = datetime.now(timezone.utc)

        def __init__(self, v):
            self.state = v
    co.hass = types.SimpleNamespace(states=types.SimpleNamespace(
        get=lambda e: St(vals[e]) if e in vals else None))
    co._now = lambda: mono[0]
    co._connected = True
    entry = types.SimpleNamespace(entry_id="E1")
    tr = MonthlyTracker(_hass(), entry, co)
    asyncio.run(tr.async_start())
    now = [datetime(2027, 1, 1, 0, 0, 30, tzinfo=tp._TZ)]

    def run(minutes, frames):
        for _ in range(minutes):
            mono[0] += 60.0; now[0] += timedelta(seconds=60)
            for d, v in frames:
                co._update_dp(d, v)
            tr._tick(now[0].astimezone(timezone.utc))
    HP, TG, HC, WW = const.DP_HP_POWER, const.DP_HEAT_GEN, const.DP_STATUS_HC, const.DP_STATUS_WW
    base = [(TG, 36.0), (HC, 1), (WW, 0)]
    run(9, base + [(HP, 30)])
    check("brine not used during the first 10 minutes", tr.model.open.in_s == 0.0)
    run(20, base + [(HP, 30)])
    o = tr.model.open
    check("then inlet, outlet and difference are recorded",
          o.in_s > 0 and near(o.in_sum / o.in_s, 11.4) and near(o.diff_sum / o.diff_s, 3.2))
    check("COP so far equals the live COP", near(o.values(False)["cop_heating"], co.cop, 0.02))
    e0, a0, s0 = o.sh_elec, o.aux, o.in_s
    vals["sensor.in"] = "15.5"
    run(1, base + [(HP, 0)]); e1, a1 = o.sh_elec, o.aux
    run(60, base + [(HP, 0)])
    check("pause: no compressor energy, no brine reading",
          o.sh_elec == e1 and o.in_s <= s0 + 60)
    check("pause with demand: standby + heating pump = 64 W", near(o.aux - a1, 0.064, 1e-6))
    a1 = o.aux; run(60, [(TG, 20.0), (HC, 9), (HP, 0)])
    check("passive cooling: pumps are left out, standby only", near(o.aux - a1, 0.024, 1e-6))
    vals["sensor.out"] = "unavailable"; vals["sensor.in"] = "11.4"
    b_in, b_out = o.in_s, o.out_s
    run(30, base + [(HP, 30)])
    check("failed outlet sensor: inlet still counts, outlet does not",
          o.in_s > b_in and o.out_s == b_out)
    h0 = o.hw_elec; run(30, [(TG, 54.0), (HC, 0), (WW, 8), (HP, 45)])
    check("hot water is booked separately", o.hw_elec > h0)

    # month change
    check("no row during the month", rows == [])
    tr.model.open.covered_s = 25 * 86400.0
    tr.model.open.sh_elec, tr.model.open.sh_heat = 500.0, 2300.0
    tr.model.open.hw_elec, tr.model.open.hw_heat = 50.0, 160.0
    tr.model.open.in_s, tr.model.open.in_sum = 3.6e5, 3.6e5 * 11.2
    tp.SENT = sys.modules["homeassistant.helpers.dispatcher"]._SENT; tp.SENT.clear()
    now[0] = datetime(2027, 1, 31, 23, 59, 20, tzinfo=tp._TZ)
    run(1, base + [(HP, 0)])
    ids = {m["statistic_id"]: (m, r) for m, r in rows}
    check("one row for each figure with a value, exactly one per month",
          all(len(r) == 1 for _, r in rows) and "hoval_can:monthly_cop_heating" in ids
          and "hoval_can:monthly_brine_difference" not in ids, sorted(ids))
    meta, r = ids["hoval_can:monthly_cop_heating"]
    check("row is dated in January", r[0]["start"].isoformat() == "2027-01-31T23:00:00+01:00"
          and r[0]["mean"] == 4.6)
    check("metadata: mean only, own source", meta["source"] == "hoval_can" and not meta["has_sum"])
    check("sensors are told", const.monthly_signal("E1") in tp.SENT)

    # sensor
    from hoval_can import sensor as S
    co.monthly_tracker = tr
    sens = {f.key: S.HovalMonthlySensor(co, types.SimpleNamespace(entry_id="E1", title="t", data={"host": "h"}), f)
            for f in FIGURES}
    check("seven sensors, unique ids", len({s._attr_unique_id for s in sens.values()}) == 7)
    check("state = last completed month", sens["cop_heating"].native_value == 4.6
          and sens["cop_heating"].extra_state_attributes["month"] == "2027-01")
    check("too little data shows Unknown", sens["brine_difference"].native_value is None)
    check("no state_class (HA must not store it hourly)",
          all(getattr(s, "_attr_state_class", None) is None for s in sens.values()))

    # restart: stored data, calibration date, rows offered again
    asyncio.run(tr.async_set_last_calibration(date(2026, 12, 26)))
    asyncio.run(tr.async_stop())
    rows.clear(); hass = _hass(()); t2 = MonthlyTracker(hass, entry, co)
    asyncio.run(t2.async_start())
    check("restart keeps months, open sums and calibration date",
          t2.model.to_dict() == tr.model.to_dict() and t2.last_calibration == date(2026, 12, 26))
    t2._tick(now[0].astimezone(timezone.utc))
    check("recorder not ready: nothing written, tried again", rows == [] and not t2._imported)
    hass.config.components.add("recorder"); mono[0] += 60
    t2._tick(now[0].astimezone(timezone.utc))
    check("closed months are offered again once",
          len(rows) == 5 and t2._imported, len(rows))
    n = len(rows); mono[0] += 60; t2._tick(now[0].astimezone(timezone.utc))
    check("not repeated every minute", len(rows) == n)
    e = [types.SimpleNamespace(entry_id="A"), types.SimpleNamespace(entry_id="E1")]
    hass.config_entries.async_entries = lambda d: e
    check("second heat pump gets its own statistic id",
          t2.statistic_id("brine_in") == "hoval_can:monthly_brine_in_e1")


def test_date():
    print("== calibration date entity ==")
    from hoval_can import date as D
    saved = []

    class Tr:
        last_calibration = None

        async def async_set_last_calibration(self, v):
            self.last_calibration = v; saved.append(v)
    d = D.HovalLastCalibrationDate(types.SimpleNamespace(monthly_tracker=Tr()),
                                   types.SimpleNamespace(entry_id="E1", title="t", data={"host": "h"}))
    d.async_write_ha_state = lambda: None
    check("empty until set", d.native_value is None)
    asyncio.run(d.async_set_value(date(2027, 2, 14)))
    check("value is stored and shown", d.native_value == date(2027, 2, 14) and saved == [date(2027, 2, 14)])


if __name__ == "__main__":
    test_model(); test_tracker(); test_date()
    print(f"\nRESULT: {'ALL PASSED' if not _F else str(len(_F)) + ' FAILED'}")
    sys.exit(1 if _F else 0)
