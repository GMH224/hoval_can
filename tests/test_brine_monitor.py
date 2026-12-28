"""Brine monitor, unknown values, address in diagnostics (v0.5.8).

    python3 tests/test_brine_monitor.py     # exit code 0 == all pass
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from datetime import datetime, timedelta, timezone

import test_protocol as tp      # installs the Home Assistant stubs

from hoval_can import brine_monitor as B, const, diagnostics as D, health as H

_F: list[str] = []


def check(label, cond, detail=""):
    print(f"  [{'OK' if cond else 'FAIL'}] {label}" + ("" if cond else f" — {detail}"))
    if not cond:
        _F.append(label)


def play(m, *parts, start=0.0, step=30):
    """parts: (minutes, value, running). Returns (time, messages)."""
    t, said = start, []
    for minutes, value, running in parts:
        for _ in range(int(minutes * 60 / step)):
            t += step
            if (new := m.step(t, f"t{int(t)}", value, running)):
                said.append(new)
    return t, said


def test_model():
    print("== state machine ==")
    m = B.BrineModel()
    check("nothing read yet: unknown", m.status is None)
    _, said = play(m, (60, 8.3, True))
    check("8 °C: normal, no message", m.status == "normal" and not said)
    m = B.BrineModel()
    _, said = play(m, (4, 4.8, True), (1, 5.1, True), (4, 4.8, True))
    check("short dips below 5 °C: nothing", not said and m.level == "normal")
    m = B.BrineModel()
    t, said = play(m, (30, 4.8, True))
    check("5 minutes below 5 °C: watch, one message", said == ["watch"] and m.status == "watch")
    t, said = play(m, (30, 3.8, True), start=t)
    check("then below 4 °C: check replaces watch, one message", said == ["check"] and m.status == "check")
    t, said = play(m, (30, 4.6, True), start=t)
    check("back above 4 °C: stays check until recovered", m.status == "check" and not said)
    t, said = play(m, (9, 6.5, True), (1, 5.9, True), (9, 6.5, False), start=t)
    check("recovery must be continuous", m.status == "check")
    t, said = play(m, (11, 6.5, False), start=t)
    check("10 minutes above 6 °C: normal", m.status == "normal" and not said)
    e = m.episodes
    check("one episode with level, lowest value and end",
          len(e) == 1 and e[0]["level"] == "check" and e[0]["lowest"] == 3.8 and e[0]["end"], e)
    m = B.BrineModel()
    _, said = play(m, (10, 3.0, True))
    check("straight below 4 °C: check only", said == ["check"], said)
    m = B.BrineModel()
    _, said = play(m, (60, 3.0, False))
    check("compressor off: no alarm, not counted as lowest", not said and m.lowest is None)
    m = B.BrineModel()
    t, _ = play(m, (10, 4.8, True))
    play(m, (10, None, True), start=t)
    check("sensor lost during an episode: unknown, never normal", m.status is None and m.level == "watch")
    m = B.BrineModel()
    t, a = play(m, (4, 4.8, True))
    _, b = play(m, (4, 4.8, True), start=t + 3600)
    check("a gap restarts the timers", not a and not b)
    m = B.BrineModel()
    t, _ = play(m, (10, 4.8, True))
    n = B.BrineModel.from_dict(json.loads(json.dumps(m.to_dict())))
    _, said = play(n, (20, 4.8, True), start=t + 60)
    check("restart during an episode: no second message", n.status == "watch" and not said and len(n.episodes) == 1)
    for bad in (None, 5, {"level": "check"}, {"episodes": [1, {}], "lowest": "x"}):
        k = B.BrineModel.from_dict(bad)
        check(f"damaged store {bad!r}", k.level == "normal" and k.lowest is None)
    m = B.BrineModel()
    t = 0.0
    for _ in range(25):
        t, _s = play(m, (6, 4.8, True), (11, 7.0, True), start=t)
    check("episode list is limited", len(m.episodes) == const.BRINE_EPISODES_MAX)


def test_glue():
    print("== with sensor and coordinator ==")
    co = tp._co_with_options({const.CONF_BRINE_OUT_ENTITY: "sensor.o"})
    now = datetime.now(timezone.utc)
    st = {}
    co.hass = types.SimpleNamespace(states=types.SimpleNamespace(get=st.get))
    b = B.BrineMonitor(co.hass, co._entry, co)
    b._store.async_delay_save = lambda *a: None
    said = []
    b._notify = lambda level, value: said.append((level, value))
    def put(v, age=0):
        st["sensor.o"] = types.SimpleNamespace(state=str(v), attributes={"unit_of_measurement": "°C"},
                                               last_reported=datetime.now(timezone.utc) - timedelta(seconds=age))
    put(4.5)
    for i in range(30):
        b._tick(now + timedelta(seconds=30 * i))
    check("not connected: no alarm", not said and b.model.status == "normal")
    co._set_connected(True)
    co._update_dp(const.DP_HP_POWER, 40)
    for i in range(30, 60):
        b._tick(now + timedelta(seconds=30 * i))
    check("running at 4.5 °C: message", said == [("watch", 4.5)], said)
    put(4.5, age=3000)
    b._tick(now + timedelta(seconds=1800))
    check("same value reported 50 minutes ago is still valid", b.model.status == "watch")
    put(4.5, age=4000)
    b._tick(now + timedelta(seconds=1830))
    check("silent for over an hour: unknown", b.model.status is None and b.snapshot()["status"] == "unknown")


def test_raw():
    print("== values without an entity ==")
    co = tp._co_with_options({})
    def f(group, dp, hexv):
        co._handle_frame(tp._frame(0x42, group, dp, bytes.fromhex(hexv))[2:-2])
    f(0x0A01, 29050, "0000c350"); f(0x0A01, 29050, "0000c351")
    f(0x3CFE, 22, "0000")
    f(0x0100, 505, "53756d6d6572")       # text
    f(0x3D10, 61000, "04")               # other group
    f(0x0A01, 29051, "0000003e")         # has an entity
    f(0x0200, 29051, "00000000")         # same number from another unit
    r = co.diagnostics_snapshot()["received_without_entity"]
    check("heat counter and pump speed are listed",
          r.get("10/1/29050") == {"last": 50001, "min": 50000, "max": 50001, "received": 2, "changes": 1}
          and "60/254/22" in r, r)
    check("texts and other groups are not", not any(k.endswith(("/505", "/61000")) for k in r))
    check("values with an entity are not, other units with the same number are",
          "10/1/29051" not in r and "2/0/29051" in r, list(r))
    check("raw values never reach the entities", 29050 not in co._data and 22 not in co._data)
    for i in range(500):
        f(0x0A01, 40000 + i, "01")
    check("list is limited", len(co._raw) == const.RAW_MAX_KEYS)


def test_address():
    print("== diagnostics without address ==")
    entry = types.SimpleNamespace(title="Hoval CAN (192.0.2.7)", version=1, unique_id="u",
                                  options={}, data={"host": "192.0.2.7", "port": 3113})
    d = asyncio.run(D.async_get_config_entry_diagnostics(None, entry))
    check("address removed from the title", "192.0.2.7" not in json.dumps(d), d["entry"])
    check("nested texts", D._without_host({"a": ["x 192.0.2.7:3113", 5, None]}, "192.0.2.7")
          == {"a": ["x **REDACTED**:3113", 5, None]})


def test_unknown_state():
    print("== operating state never received ==")
    co = tp._co_with_options({})
    co._set_connected(True)
    tr = H.HealthTracker(co.hass, co._entry, co)
    tr._start_mono = -1e9
    seen = []
    tr.model.add_sample = seen.append
    tr._store.async_delay_save = lambda *a: None
    now = datetime.now(timezone.utc)
    vals = {const.DP_MODULATION: 40.0, const.DP_THERMAL_POWER: 6.0, const.DP_STATUS_HC: 1,
            const.DP_HEAT_GEN: 35.0}
    for k, v in vals.items():
        co._update_dp(k, v)
    tr._tick(now)
    check("hot water status missing: unobserved, not heating", seen[-1].blind is True)
    co._update_dp(const.DP_STATUS_WW, 0)
    tr._tick(now)
    check("all received: observed", seen[-1].blind is False)


def main() -> int:
    for t in (test_model, test_glue, test_raw, test_address, test_unknown_state):
        t()
    print()
    print("RESULT: " + (f"{len(_F)} FAILED\n  - " + "\n  - ".join(_F) if _F else "ALL PASS"))
    return 1 if _F else 0


if __name__ == "__main__":
    sys.exit(main())
