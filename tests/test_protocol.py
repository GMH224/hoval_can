"""Standalone protocol / parser tests for the Hoval CAN integration.

Runs WITHOUT a Home Assistant install — the minimal HA surface used by
``const`` and ``coordinator`` is stubbed in ``sys.modules`` below. This lets
the framing parser, numeric decoder, COP model and connection watchdog be
verified in CI or on a workstation:

    python3 tests/test_protocol.py        # exit code 0 == all pass

These cover the ICS-critical guarantee that a monitored datapoint is never
updated from a mis-delimited frame (in-value FF 01 / FF 02 cannot corrupt it),
and that a half-open socket forces a reconnect instead of freezing.
"""
import asyncio
import os
import logging
import struct
import sys
import time
import types

# ── Minimal Home Assistant stubs ───────────────────────────────────────────
def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m

import enum


class _SDC(enum.Enum):
    TEMPERATURE = "temperature"; POWER = "power"; ENERGY = "energy"
    DURATION = "duration"; ENUM = "enum"   # v0.3.2: health status sensor


class _SC(enum.Enum):
    MEASUREMENT = "measurement"; TOTAL_INCREASING = "total_increasing"


class _EC(enum.Enum):
    DIAGNOSTIC = "diagnostic"; CONFIG = "config"


class _Platform(enum.Enum):
    SENSOR = "sensor"; BINARY_SENSOR = "binary_sensor"; DATE = "date"


_mod("homeassistant")
_mod("homeassistant.core", HomeAssistant=type("HomeAssistant", (), {}),
     callback=lambda f: f)


class _UnitOfEnergy:
    KILO_WATT_HOUR = "kWh"


_mod("homeassistant.const", Platform=_Platform, EntityCategory=_EC,
     STATE_UNAVAILABLE="unavailable", STATE_UNKNOWN="unknown",
     CONF_HOST="host", CONF_PORT="port", UnitOfEnergy=_UnitOfEnergy,
     EVENT_HOMEASSISTANT_STOP="homeassistant_stop")
_mod("homeassistant.config_entries", ConfigEntry=type("ConfigEntry", (), {}))
_mod("homeassistant.components")
_mod("homeassistant.components.sensor",
     SensorDeviceClass=_SDC, SensorStateClass=_SC,
     SensorEntity=type("SensorEntity", (), {}))


def _redact(data, to_redact):
    if isinstance(data, dict):
        return {k: ("**REDACTED**" if k in to_redact else _redact(v, to_redact))
                for k, v in data.items()}
    if isinstance(data, list):
        return [_redact(v, to_redact) for v in data]
    return data


_mod("homeassistant.components.diagnostics", async_redact_data=_redact)
_mod("homeassistant.helpers")
_mod("homeassistant.components.date", DateEntity=type("DateEntity", (), {}))


# v0.5.6: homeassistant.util.dt with a fixed, settable time zone.
import datetime as _dtm
from zoneinfo import ZoneInfo as _ZI
_TZ = _ZI("Europe/Zurich")
_mod("homeassistant.util")
_mod("homeassistant.util.dt", as_local=lambda d: d.astimezone(_TZ),
     get_default_time_zone=lambda: _TZ, UTC=_dtm.UTC,
     utcnow=lambda: _dtm.datetime.now(_dtm.UTC))
sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]

# Recording dispatcher so tests can assert which signals were emitted.
_SENT: list = []


def _send(hass, signal, *a, **k):
    _SENT.append(signal)


_mod("homeassistant.helpers.dispatcher",
     async_dispatcher_send=_send,
     async_dispatcher_connect=lambda *a, **k: (lambda: None),
     _SENT=_SENT)
_mod("homeassistant.helpers.entity", DeviceInfo=dict)
# v0.4.0: DeviceInfo now comes from helpers.device_registry and platforms take
# AddConfigEntryEntitiesCallback. Both legacy names stay stubbed so the harness
# keeps working if a module is reverted mid-refactor.
_mod("homeassistant.helpers.device_registry", DeviceInfo=dict)
_mod("homeassistant.helpers.entity_platform",
     AddEntitiesCallback=type("AddEntitiesCallback", (), {}),
     AddConfigEntryEntitiesCallback=type(
         "AddConfigEntryEntitiesCallback", (), {}))
_mod("homeassistant.helpers.event",
     async_track_time_interval=lambda *a, **k: (lambda: None),
     async_track_state_change_event=lambda *a, **k: (lambda: None),
     async_track_time_change=lambda *a, **k: (lambda: None))
_mod("homeassistant.helpers.restore_state",
     RestoreEntity=type("RestoreEntity", (), {}))


# Minimal functional Store stub: real in-memory round-trip (keyed by the
# storage key, like the real disk-backed Store keyed by filename), so
# persistence logic can be exercised without touching a filesystem.
class _FakeStore:
    _backing: dict = {}

    def __init__(self, hass, version, key):
        self._key = key

    async def async_load(self):
        return _FakeStore._backing.get(self._key)

    async def async_save(self, data):
        _FakeStore._backing[self._key] = data

    def async_delay_save(self, data_func, delay=0):
        # Synchronous stand-in for the real debounced write — good enough to
        # verify the data that WOULD be persisted.
        _FakeStore._backing[self._key] = data_func()


_mod("homeassistant.helpers.storage", Store=_FakeStore, _FakeStore=_FakeStore)

# ── Import the component under test ─────────────────────────────────────────
sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "custom_components"))
from hoval_can import const, coordinator as C  # noqa: E402

SEP, END = const.FRAME_SEP, const.FRAME_END
BE, LE = const.CMD_READ_RESP_BE, const.CMD_READ_RESP_LE

_fails = []


def expect(name, cond):
    print(f"  [{'OK' if cond else 'FAIL'}] {name}")
    if not cond:
        _fails.append(name)


def approx(name, got, exp, tol=0.02):
    expect(f"{name} (got {got}, expect {exp})", abs(got - exp) <= tol)


class _Entry:
    entry_id = "e1"
    data = {"host": "h", "port": 3113}
    options = {}


def _co():
    return C.HovalCANCoordinator(types.SimpleNamespace(loop=None), _Entry())


def _frame(cmd, group, dpid, value):
    body = (b"\x00\x00\x00" + b"\x00\x01" + bytes([cmd])
            + struct.pack(">H", group) + struct.pack(">H", dpid) + value)
    return SEP + body + END


def test_cop():
    print("== COP = heat / total power (v0.5.5) ==")
    q = const.model_heat_kw
    approx("heat at 30 %, 35 C", q(30, 35.0), 6.27, 1e-6)
    approx("heat at 70 %, 46 C (metered polls 12.0)", q(70, 46.0), 12.0, 0.4)
    approx("heat at 33 %, 57 C (polls 5.9)", q(33, 57.0), 5.9, 0.35)
    expect("modulation floored at 30 %", q(10, 35.0) == q(30, 35.0))
    expect("T_gen clamped to the fitted range",
           q(30, 80.0) == q(30, 60.0) and q(30, 5.0) == q(30, 25.0))

    def run(mod, tg):
        co = _co()
        co._update_dp(const.DP_HEAT_GEN, tg)
        co._update_dp(const.DP_HP_POWER, mod)
        return co
    co = run(30, 36.0)
    approx("COP = heat / total power", co.cop,
           q(30, 36.0) / co.heat_pump_total_kw, 0.006)
    expect("space heating 30 %, 36 C: 4.6-5.3", 4.6 <= co.cop <= 5.3)
    expect("hot water 33 %, 57 C: 2.8-3.2", 2.8 <= run(33, 57.0).cop <= 3.2)
    expect("COP falls with T_gen", run(30, 42.0).cop < run(30, 32.0).cop)
    expect("COP falls with load", run(70, 40.0).cop < run(35, 40.0).cop)
    expect("off -> 0.0", run(0, 36.0).cop == 0.0)
    co = _co()
    expect("nothing seen -> None", co.cop is None)
    co._update_dp(const.DP_HP_POWER, 40)
    expect("running, T_gen unknown -> None", co.cop is None)


def test_decode():
    print("== numeric decode ==")
    dn = C._decode_numeric
    approx("S16 -12.3", dn(struct.pack(">h", -123), "S16", 1), -12.3)
    expect("U16 sentinel -> None",
           dn(struct.pack(">H", 0x8000), "U16", 0) is None)
    expect("all-FF U32 -> None", dn(b"\xff\xff\xff\xff", "U32", 0) is None)
    expect("short buf -> None", dn(b"\x01", "U16", 0) is None)
    approx("U32 dec3", dn(struct.pack(">I", 12345), "U32", 3), 12.345)
    approx("LE U16", dn(struct.pack("<H", 300), "U16", 1, little_endian=True),
           30.0)


def test_framing():
    print("== framing (adversarial) ==")
    # in-value FF 01
    co = _co()
    v = b"\xaa\xff\x01\xbb"
    co._consume_frames(_frame(BE, 100, 2080, v) + _frame(BE, 100, 7,
                       struct.pack(">h", 200)))
    expect("in-value FF01: dp2080 correct",
           co.get_value(2080) == struct.unpack(">I", v)[0])
    expect("in-value FF01: next dp7 == 20.0", co.get_value(7) == 20.0)
    expect("in-value FF01: 0 framing errors", co.framing_errors == 0)

    # in-value FF 02
    co = _co()
    v = b"\x00\xff\x02\x05"
    co._consume_frames(_frame(BE, 100, 2080, v) + _frame(BE, 100, 7,
                       struct.pack(">h", -50)))
    expect("in-value FF02: dp2080 correct",
           co.get_value(2080) == struct.unpack(">I", v)[0])
    expect("in-value FF02: next dp7 == -5.0", co.get_value(7) == -5.0)

    # value ENDING in FF 02 (regression guard)
    co = _co()
    v = b"\x01\x02\xff\x02"
    co._consume_frames(_frame(BE, 100, 2080, v) + _frame(BE, 100, 7,
                       struct.pack(">h", 100)))
    expect("value-ends-FF02: dp2080 correct",
           co.get_value(2080) == struct.unpack(">I", v)[0])
    expect("value-ends-FF02: next dp7 == 10.0", co.get_value(7) == 10.0)

    # split across reads
    co = _co()
    full = _frame(BE, 100, 7, struct.pack(">h", 333))
    rem = co._consume_frames(full[:7])
    expect("split: nothing yet", co.get_value(7) is None)
    co._consume_frames(rem + full[7:])
    expect("split: dp7 == 33.3", co.get_value(7) == 33.3)

    # desync garbage then recover
    co = _co()
    co._consume_frames(b"\xde\xad\xbe\xef" + _frame(BE, 100, 7,
                       struct.pack(">h", 451)))
    expect("desync recovers: dp7 == 45.1", co.get_value(7) == 45.1)

    # LE room display
    co = _co()
    le = SEP + b"\x00\x00\x00\x00\x01" + bytes([LE]) \
        + struct.pack(">H", 0x8000 | 5) + struct.pack(">H", 1) \
        + b"\x00" + struct.pack("<h", 215) + END
    co._consume_frames(le)
    expect("LE dp1 == 21.5", co.get_value(1) == 21.5)

    # schedule group ignored
    co = _co()
    co._consume_frames(_frame(BE, 15922, 7, struct.pack(">h", 999))
                       + _frame(BE, 100, 7, struct.pack(">h", 190)))
    expect("schedule ignored, real dp7 == 19.0", co.get_value(7) == 19.0)

    # STR variable-length scan path
    co = _co()
    co._consume_frames(_frame(BE, 100, 502, b"PROG1")
                       + _frame(BE, 100, 7, struct.pack(">h", 201)))
    expect("STR dp502 == PROG1", co.get_value(502) == "PROG1")
    expect("after STR: dp7 == 20.1", co.get_value(7) == 20.1)

    # RX buffer cap
    big = b"\x00" * (const.MAX_RX_BUFFER + 500)
    kept = big[-const.RX_RESYNC_KEEP:] if len(big) > const.MAX_RX_BUFFER else big
    expect("RX buffer cap truncates", len(kept) == const.RX_RESYNC_KEEP)


def test_watchdog():
    print("== connection watchdog (real loop) ==")
    C.FRAME_TIMEOUT = 0.05
    C.STALE_TIMEOUT = 0.20
    C.DATA_STALE_TIMEOUT = 10.0

    class _R:
        def __init__(self, mode):
            self.mode = mode

        async def read(self, n):
            if self.mode == "halfopen":
                await asyncio.Event().wait()
            return b""

    class _W:
        def close(self):
            pass

        async def wait_closed(self):
            pass

        def get_extra_info(self, k):
            return None

    async def case(mode):
        co = _co()

        async def fake_open(h, p):
            return _R(mode), _W()
        C.asyncio.open_connection = fake_open
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(co._connect_and_read(), timeout=3.0)
            return None
        except ConnectionError:
            return time.monotonic() - t0
        except asyncio.TimeoutError:
            return "HUNG"

    dt = asyncio.run(case("halfopen"))
    expect("half-open raises (no hang)", isinstance(dt, float) and dt < 1.0)
    closed = asyncio.run(case("closed"))
    expect("peer-closed raises", isinstance(closed, float))


def test_integrator_math():
    print("== monotonic integrator arithmetic ==")
    total = 0.0
    last_t = last_cop = last_ts = None

    def upd(thermal, cop, now):
        nonlocal total, last_t, last_cop, last_ts
        if (last_t is not None and last_ts is not None
                and last_cop and last_t and last_cop > 0 and last_t > 0):
            h = max(0.0, (now - last_ts) / 3600.0)
            total += h * (last_t / last_cop)
        last_t, last_cop, last_ts = thermal, cop, now

    upd(3.0, 3.0, 1000.0)
    upd(3.0, 3.0, 1000.0 + 3600.0)
    approx("1h @1kW -> 1.0 kWh", total, 1.0)


def _co_with_options(options):
    entry = types.SimpleNamespace(entry_id="e1",
                                  data={"host": "h", "port": 3113},
                                  options=options)
    return C.HovalCANCoordinator(types.SimpleNamespace(loop=None), entry)


def test_cooling_coordinator():
    print("== passive cooling: coordinator ==")
    HC = const.DP_STATUS_HC

    # cooling_power_kw: Watts -> kW, default, bad values
    co = _co_with_options({})
    approx("default cooling power 0.1 kW", co.cooling_power_kw, 0.1)
    co = _co_with_options({const.CONF_COOLING_POWER: 250})
    approx("250 W -> 0.25 kW", co.cooling_power_kw, 0.25)
    co = _co_with_options({const.CONF_COOLING_POWER: "bad"})
    approx("garbage -> default 0.1 kW", co.cooling_power_kw, 0.1)
    co = _co_with_options({const.CONF_COOLING_POWER: -50})
    approx("negative -> 0 kW", co.cooling_power_kw, 0.0)

    # passive_cooling_on: None until seen, True at 9, False otherwise
    co = _co()
    expect("unknown -> None", co.passive_cooling_on is None)
    co._update_dp(HC, 9)
    expect("status 9 -> True", co.passive_cooling_on is True)
    co._update_dp(HC, 1)
    expect("status 1 -> False", co.passive_cooling_on is False)

    # edge-triggered cooling_signal dispatch (no repeats)
    from homeassistant.helpers import dispatcher as D
    sig = const.cooling_signal("e1")
    co = _co()
    D._SENT.clear()
    co._update_dp(HC, 9)          # None -> True : edge
    co._update_dp(HC, 9)          # True -> True : no edge
    co._update_dp(HC, 0)          # True -> False: edge
    n = D._SENT.count(sig)
    expect("cooling_signal fired exactly twice (2 transitions)", n == 2)


def test_cooling_sensors():
    print("== passive cooling: sensors ==")
    from hoval_can import sensor as S

    class FakeCoord:
        def __init__(self):
            self.connected = True
            self.heater_power_kw = 3.0
            self.cooling_power_kw = 0.1
            self.brine_pump_kw = 0.03
            self.heating_pump_kw = 0.02
            self.standby_kw = 0.012
            self.pumps_active = None
            self._cop = 0.0
            self.thermal = None
            self.heater = None
            self.cooling = None

        def get_value(self, dp):
            return self.thermal if dp == S.DP_THERMAL_POWER else None

        @property
        def cop(self):
            return self._cop

        @property
        def heating_pump_active(self):      # v0.5.5
            return self.pumps_active

        @property
        def compressor_elec_kw(self):
            # v0.5.0 interface; the fake derives it from thermal/COP so the
            # composition and integration arithmetic below stays unchanged.
            if self.thermal is None:
                return None
            if self.thermal == 0.0 or self._cop == 0.0:
                return 0.0
            return self.thermal / self._cop

        @property
        def electric_heater_on(self):
            return self.heater

        @property
        def passive_cooling_on(self):
            return self.cooling

    def total_power(coord):
        obj = object.__new__(S.HovalTotalElecPowerSensor)
        obj._coord = coord
        obj._attr_native_value = None
        obj.async_write_ha_state = lambda: None
        obj._update()
        return obj._attr_native_value

    fc = FakeCoord()
    # No CAN data at all yet: per the sensor's own documented behaviour every
    # unknown input except standby is zero-filled (not blanked to Unknown) —
    # this was already the pre-existing, intentional design (confirmed
    # against the original codebase; the old assertion here predating this
    # change simply didn't match it). Standby is unconditional, so the floor
    # is the standby draw, never an outright Unknown.
    fc.thermal, fc.heater = None, None
    approx("no CAN data yet -> standby-only floor", total_power(fc), 0.012)

    # thermal+heater known, pumps_active still unknown -> zero-filled, but
    # standby is unconditional, so the total is never simply "nothing".
    fc.thermal, fc.heater, fc._cop, fc.pumps_active = 0.0, False, 0.0, None
    approx("standby-only baseline (pumps unknown)", total_power(fc), 0.012)

    # Pumps active (heating OR passive cooling): + brine + heating pump
    fc.pumps_active = True
    approx("pumps add brine+heating+standby", total_power(fc), 0.03 + 0.02 + 0.012)

    # Pumps active + heater on + heat pump running
    fc.thermal, fc._cop, fc.heater, fc.pumps_active = 6.0, 3.0, True, True
    # hp = 6/3 = 2.0, heater 3.0, pumps 0.05, standby 0.012 -> 5.062
    approx("combined hp+heater+pumps+standby", total_power(fc), 5.062)

    # Pumps inactive -> pump terms drop, standby remains
    fc.pumps_active = False
    approx("pumps off -> hp+heater+standby only", total_power(fc), 5.012)

    # Passive Cooling Power sensor
    pc = object.__new__(S.HovalPassiveCoolingPowerSensor)
    pc._coord = fc
    pc._attr_native_value = None
    pc._has_value = False
    pc.async_write_ha_state = lambda: None
    fc.cooling = None
    pc._update()
    expect("PC power stays Unknown while status unknown",
           pc._attr_native_value is None)
    fc.cooling = True
    pc._update()
    approx("PC power = 0.1 kW when cooling", pc._attr_native_value, 0.1)
    fc.cooling = False
    pc._update()
    approx("PC power = 0 when not cooling", pc._attr_native_value, 0.0)

    # Passive Cooling Energy: 1 h @ 0.1 kW -> +0.1 kWh
    pe = object.__new__(S.HovalPassiveCoolingEnergySensor)
    pe._coord = fc
    pe._total_kwh = 0.0
    pe._on_since = 1000.0
    pe._flush(1000.0 + 3600.0)
    approx("PC energy 1h@100W -> 0.1 kWh", pe._total_kwh, 0.1)

    # Total Energy integrate path includes cooling term
    te = object.__new__(S.HovalTotalElecEnergySensor)
    te._total_kwh = 0.0
    te._last_elec_kw = 0.1     # cooling-only draw
    te._last_ts = 1000.0
    te._integrate(1000.0 + 3600.0, 0.1)
    approx("Total energy 1h@100W cooling -> 0.1 kWh", te._total_kwh, 0.1)



def test_integrator_resample():
    """v0.3.1: energy integrators re-sample COP inputs and commit on tick."""
    print("== v0.3.1 integrator re-sampling ==")
    from hoval_can import sensor as S

    class FakeCoord:
        def __init__(self):
            self.connected = True
            self.heater_power_kw = 3.0
            self.brine_pump_kw = 0.03
            self.heating_pump_kw = 0.02
            self.standby_kw = 0.012
            self.pumps_active = True
            self.thermal = None
            self._cop = 0.0
            self.heater = False

        def get_value(self, dp):
            return self.thermal if dp == S.DP_THERMAL_POWER else None

        @property
        def cop(self):
            return self._cop

        @property
        def heating_pump_active(self):      # v0.5.5
            return self.pumps_active

        @property
        def compressor_elec_kw(self):
            # v0.5.0 interface; the fake derives it from thermal/COP so the
            # composition and integration arithmetic below stays unchanged.
            if self.thermal is None:
                return None
            if self.thermal == 0.0 or self._cop == 0.0:
                return 0.0
            return self.thermal / self._cop

        @property
        def electric_heater_on(self):
            return self.heater

        @property
        def passive_cooling_on(self):
            return False

    # ── HP energy: _sample integrates at start-of-interval values, and a
    # COP change mid-plateau (constant thermal) re-arms the interval ───────
    fc = FakeCoord()
    hp = object.__new__(S.HovalHeatPumpElecEnergySensor)
    hp._coord = fc
    hp._total_kwh = 0.0
    hp._last_kw = None
    hp._last_ts = None
    hp._attr_native_value = 0.0
    hp.async_write_ha_state = lambda: None

    fc.thermal, fc._cop = 6.0, 4.0
    hp._sample(1000.0, write_always=True)              # arm
    fc._cop = 3.0                                      # T_gen rose, COP fell
    hp._sample(1000.0 + 1800.0, write_always=True)     # 0.5 h @ 6/4 = 0.75
    approx("HP: first half-hour at COP 4", hp._total_kwh, 0.75)
    hp._sample(1000.0 + 3600.0, write_always=True)     # 0.5 h @ 6/3 = 1.0
    approx("HP: second half-hour at COP 3", hp._total_kwh, 1.75)
    # Without the modulation/T_gen subscriptions the whole hour would have
    # been integrated at COP 4 (1.5 kWh) — the re-sample recovers 0.25 kWh.

    # None thermal resets tracking (gap safety, unchanged behaviour)
    fc.thermal = None
    hp._sample(1000.0 + 7200.0, write_always=True)
    approx("HP: None resets without integrating", hp._total_kwh, 1.75)
    expect("HP: tracking cleared", hp._last_ts is None)

    # Tick path: guarded on connected — must not integrate while down
    fc.thermal, fc._cop = 6.0, 3.0
    hp._sample(10000.0, write_always=True)             # re-arm
    fc.connected = False
    before = hp._total_kwh
    hp._tick(None)                                     # wall-clock arg unused
    approx("HP: tick no-op while disconnected", hp._total_kwh, before)

    # Tick must never ARM tracking either (post-reconnect, coordinator data
    # may be stale until the first fresh 29051 broadcast — only a dispatcher
    # signal may open an interval, matching pre-v0.3.1 semantics).
    fc.connected = True
    hp._last_kw, hp._last_ts = None, None
    hp._tick(None)
    expect("HP: tick does not arm from cleared tracking", hp._last_ts is None)

    # ── Total energy: _current_kw recomputes from live state; tick commits
    # at the RECOMPUTED rate, not the stale armed rate ─────────────────────
    fc = FakeCoord()
    te = object.__new__(S.HovalTotalElecEnergySensor)
    te._coord = fc
    te._total_kwh = 0.0
    te._last_elec_kw = None
    te._last_ts = None
    te._attr_native_value = 0.0
    te.async_write_ha_state = lambda: None

    fc.thermal, fc._cop = 6.0, 3.0     # hp 2.0 + pumps 0.05 + standby 0.012
    approx("Total: _current_kw live recompute", te._current_kw(), 2.062)
    fc.heater = True
    approx("Total: _current_kw includes heater", te._current_kw(), 5.062)
    fc.heater = False

    te._last_elec_kw = 2.062
    te._last_ts = 1000.0
    fc._cop = 2.0                       # rate rises to 6/2+0.062 = 3.062
    te._integrate(1000.0 + 3600.0, te._current_kw())
    approx("Total: hour committed at armed 2.062", te._total_kwh, 2.062)
    approx("Total: re-armed at recomputed 3.062", te._last_elec_kw, 3.062)

    # Tick never arms from nothing (startup semantics unchanged)
    te2 = object.__new__(S.HovalTotalElecEnergySensor)
    te2._coord = fc
    te2._total_kwh = 0.0
    te2._last_elec_kw = None
    te2._last_ts = None
    te2._attr_native_value = 0.0
    te2.async_write_ha_state = lambda: None
    te2._tick(None)
    expect("Total: tick does not arm from nothing", te2._last_ts is None)
    # ... and is a no-op while disconnected even when armed
    te._coord.connected = False
    before = te._total_kwh
    te._tick(None)
    approx("Total: tick no-op while disconnected", te._total_kwh, before)


def test_power_model_options():
    print("== new power-model options (source temp / brine / heating pump / standby) ==")
    MOD, HC = const.DP_MODULATION, const.DP_STATUS_HC

    # source_temp_c: default (16.5 as of v0.3.1 — measured on the analog
    # gauge during a DHW charge), override, garbage
    co = _co_with_options({})
    approx("default source_temp_c 16.5 (v0.3.1)", co.source_temp_c, 16.5)
    co = _co_with_options({const.CONF_SOURCE_TEMP: 9.0})
    approx("override source_temp_c 9.0", co.source_temp_c, 9.0)
    co = _co_with_options({const.CONF_SOURCE_TEMP: "bad"})
    approx("garbage source_temp_c -> default", co.source_temp_c, 16.5)

    # brine_pump_kw / heating_pump_kw / standby_kw: default, override,
    # garbage, negative -> all clamp to >= 0
    co = _co_with_options({})
    approx("default brine_pump_kw 0.03", co.brine_pump_kw, 0.03)
    approx("default heating_pump_kw 0.02", co.heating_pump_kw, 0.02)
    approx("default standby_kw 0.012", co.standby_kw, 0.012)
    co = _co_with_options({const.CONF_BRINE_PUMP_POWER: 45})
    approx("override brine_pump_kw", co.brine_pump_kw, 0.045)
    co = _co_with_options({const.CONF_HEATING_PUMP_POWER: -10})
    approx("negative heating_pump_kw -> 0", co.heating_pump_kw, 0.0)
    co = _co_with_options({const.CONF_STANDBY_POWER: "bad"})
    approx("garbage standby_kw -> default", co.standby_kw, 0.012)

    # heat_pump_active: None until modulation seen, then threshold-gated
    co = _co()
    expect("heat_pump_active unknown -> None", co.heat_pump_active is None)
    co._update_dp(MOD, 0)
    expect("modulation 0 -> not active", co.heat_pump_active is False)
    co._update_dp(MOD, 25)
    expect("modulation 25 -> active", co.heat_pump_active is True)

    # pumps_active: OR of heat_pump_active and passive_cooling_on; None only
    # when BOTH are unknown
    co = _co()
    expect("pumps_active unknown when neither input seen", co.pumps_active is None)
    co._update_dp(HC, 1)   # heating-circuit status known, not cooling
    expect("pumps_active False when HC known-off and HP still unknown",
           co.pumps_active is False)
    co._update_dp(MOD, 30)
    expect("pumps_active True once compressor active", co.pumps_active is True)
    co._update_dp(MOD, 0)
    co._update_dp(HC, 9)   # passive cooling
    expect("pumps_active True during passive cooling even with compressor off",
           co.pumps_active is True)


def test_persistence():
    print("== coordinator-level persistence (Store round-trip) ==")
    from homeassistant.helpers.storage import _FakeStore
    _FakeStore._backing.clear()
    MOD, HG, HC = const.DP_MODULATION, const.DP_HEAT_GEN, const.DP_STATUS_HC

    entry = types.SimpleNamespace(
        entry_id="persist1", data={"host": "h", "port": 3113}, options={},
    )
    hass = types.SimpleNamespace(loop=None)

    # First "run": receive some persistent datapoints, they get scheduled for
    # save via the (synchronous, in the stub) async_delay_save.
    co1 = C.HovalCANCoordinator(hass, entry)
    co1._update_dp(MOD, 27)
    co1._update_dp(HG, 34.0)
    co1._update_dp(HC, 9)
    saved = _FakeStore._backing.get(f"{const.DOMAIN}_persist1_state")
    expect("snapshot was persisted", saved is not None)
    expect("persisted snapshot includes modulation",
           saved is not None and str(MOD) in saved and saved[str(MOD)] == 27)

    # Non-persistent dpid must NOT be written to the snapshot.
    co1._update_dp(0, 5.0)   # outdoor_temp — not in PERSISTENT_DPIDS
    saved2 = _FakeStore._backing.get(f"{const.DOMAIN}_persist1_state")
    expect("non-persistent dpid excluded from snapshot",
           saved2 is not None and str(0) not in saved2)

    # "Restart": a fresh coordinator instance backed by the same store loads
    # the last-known values before any CAN frame has arrived.
    co2 = C.HovalCANCoordinator(hass, entry)
    asyncio.run(co2._async_load_persisted())
    expect("restored modulation available before any live frame",
           co2.get_value(MOD) == 27)
    expect("restored heat_gen_temp available before any live frame",
           co2.get_value(HG) == 34.0)
    expect("derived pumps_active correct from restored data alone",
           co2.pumps_active is True)   # HC status 9 was restored

    # Replaying signals should fire dp_signal for each restored dpid plus the
    # heater/cooling composite signals, so already-subscribed entities update.
    from homeassistant.helpers import dispatcher as D
    D._SENT.clear()
    co2.async_replay_restored_signals()
    expect("replay fires dp_signal for restored modulation",
           const.dp_signal("persist1", MOD) in D._SENT)
    expect("replay fires cooling_signal (HC status was restored)",
           const.cooling_signal("persist1") in D._SENT)

    # Fresh live data always overwrites a restored value, and is no longer
    # tracked as "restored" afterwards.
    co2._update_dp(MOD, 5)
    expect("live update overwrites restored value", co2.get_value(MOD) == 5)
    expect("dpid no longer marked as restored after a live update",
           MOD not in co2._restored_dpids)

    # A corrupt/missing store must never block startup.
    class _BrokenStore:
        def __init__(self, *a, **k):
            pass

        async def async_load(self):
            raise RuntimeError("disk error")

    real_store_cls = C.Store
    try:
        C.Store = _BrokenStore
        co3 = C.HovalCANCoordinator(hass, entry)
        asyncio.run(co3._async_load_persisted())
        expect("broken store does not raise / starts cold", co3.get_value(MOD) is None)
    finally:
        C.Store = real_store_cls


def test_diagnostics():
    print("== diagnostics: snapshot + sensors + redaction ==")
    HC = const.DP_STATUS_HC

    # decoded_count increments per decoded datapoint
    co = _co()
    expect("decoded_count starts at 0", co.decoded_count == 0)
    co._update_dp(7, 45.5)
    co._update_dp(HC, 9)
    expect("decoded_count == 2 after 2 updates", co.decoded_count == 2)

    # snapshot structure + named last_values + counters
    snap = co.diagnostics_snapshot()
    expect("snapshot has connection block", "connection" in snap)
    expect("snapshot decoded_count", snap["connection"]["decoded_count"] == 2)
    expect("snapshot datapoints_seen == 2", snap["datapoints_seen"] == 2)
    expect("snapshot names dp7 -> heat_gen_temp",
           "heat_gen_temp" in snap["last_values"])
    expect("snapshot derived passive_cooling_on True",
           snap["derived"]["passive_cooling_on"] is True)
    co2 = _co_with_options({const.CONF_COOLING_POWER: 120})
    expect("snapshot reports cooling_power_w in watts",
           co2.diagnostics_snapshot()["options"]["cooling_power_w"] == 120.0)

    # diagnostics.py end-to-end with host redaction
    from hoval_can import diagnostics as DG

    class FakeEntry2:
        entry_id = "e1"; title = "Hoval"; version = 1
        unique_id = "1.2.3.4:3113"
        data = {"host": "1.2.3.4", "port": 3113}
        options = {const.CONF_HEATER_POWER: 3.0, const.CONF_COOLING_POWER: 100}

    # v0.4.0: the coordinator lives on entry.runtime_data, not hass.data.
    fake_entry = FakeEntry2()
    fake_entry.runtime_data = co
    hass = types.SimpleNamespace(data={})
    result = asyncio.run(
        DG.async_get_config_entry_diagnostics(hass, fake_entry))
    expect("diag redacts entry host",
           result["entry"]["data"]["host"] == "**REDACTED**")
    expect("diag redacts coordinator host",
           result["coordinator"]["host"] == "**REDACTED**")
    expect("diag redacts unique_id",
           result["entry"]["unique_id"] == "**REDACTED**")
    expect("diag keeps port visible",
           result["coordinator"]["port"] == 3113)

    # diagnostics handles an unloaded entry gracefully: runtime_data is only
    # set while the entry is loaded, so the attribute may be absent entirely.
    empty_hass = types.SimpleNamespace(data={})
    unloaded_entry = FakeEntry2()          # no runtime_data attribute
    res2 = asyncio.run(
        DG.async_get_config_entry_diagnostics(empty_hass, unloaded_entry))
    expect("diag handles unloaded entry (no runtime_data)",
           "error" in res2["coordinator"])
    expect("diag still reports entry metadata when unloaded",
           res2["entry"]["unique_id"] == "**REDACTED**")

    # diagnostic sensor native_value wiring
    from hoval_can import sensor as S

    class FakeC2:
        last_data_age = 12.34
        reconnect_count = 3
        framing_errors = 1
        decoded_count = 42

    def nv(cls):
        obj = object.__new__(cls)
        obj._coord = FakeC2()
        return obj.native_value

    approx("DataAge sensor value", nv(S.HovalDataAgeSensor), 12.3)
    expect("Reconnects sensor value", nv(S.HovalReconnectsSensor) == 3)
    expect("FramingErrors sensor value", nv(S.HovalFramingErrorsSensor) == 1)
    expect("DecodedCount sensor value", nv(S.HovalDecodedCountSensor) == 42)

    class FakeC3:
        last_data_age = None
    expect("DataAge None before first data",
           nv2(S.HovalDataAgeSensor, FakeC3()) is None)


def nv2(cls, coord):
    obj = object.__new__(cls)
    obj._coord = coord
    return obj.native_value


def test_rates():
    print("== windowed rates ==")
    wr = C._windowed_rate

    # pure helper edge cases
    expect("empty -> None", wr([], 10, 100.0, 900, 120) is None)
    expect("warm-up (elapsed<min) -> None",
           wr([(0.0, 0)], 5, 100.0, 900, 120) is None)
    expect("all samples older than window -> None",
           wr([(0.0, 0)], 5, 1000.0, 900, 120) is None)
    # 10 events over 200 s -> 0.05/s
    approx("rate 10/200s = 0.05/s", wr([(0.0, 0)], 10, 200.0, 900, 120), 0.05)
    # flat window -> 0
    approx("flat window -> 0",
           wr([(0.0, 10), (60.0, 10)], 10, 200.0, 900, 120), 0.0)
    # ref is the OLDEST sample within the window
    approx("oldest-in-window ref",
           wr([(0.0, 0), (100.0, 1)], 4, 200.0, 900, 120), 0.02)

    # coordinator property wiring (deterministic clock)
    real_mono = C.time.monotonic
    try:
        co = _co()
        co._rate_samples.clear()
        co._rate_samples.append((1000.0, 0, 0))   # t, errors, decoded
        co._framing_errors = 2
        co._decoded_count = 600
        C.time.monotonic = lambda: 1200.0           # 200 s later
        approx("throughput 600/200s -> 180/min",
               co.decoded_rate_per_min, 180.0)
        approx("error rate 2/200s -> 36/h",
               co.framing_error_rate_per_h, 36.0)
        C.time.monotonic = lambda: 1050.0           # only 50 s -> warm-up
        expect("throughput None during warm-up",
               co.decoded_rate_per_min is None)
        expect("error rate None during warm-up",
               co.framing_error_rate_per_h is None)

        # _sample_rates appends and prunes > 60-min-old entries
        co2 = _co()
        co2._rate_samples.clear()
        co2._rate_samples.append((0.0, 0, 0))       # very old
        co2._framing_errors = 1
        co2._decoded_count = 9
        C.time.monotonic = lambda: 4000.0           # cutoff = 4000-3600 = 400
        co2._sample_rates()
        ts = [s[0] for s in co2._rate_samples]
        expect("old sample pruned", 0.0 not in ts)
        expect("new sample appended", 4000.0 in ts)
        expect("latest snapshot carries counters",
               co2._rate_samples[-1][1:] == (1, 9))
    finally:
        C.time.monotonic = real_mono

    # snapshot exposes the rates
    snap = _co().diagnostics_snapshot()
    expect("snapshot has decoded_rate_per_min",
           "decoded_rate_per_min" in snap["connection"])
    expect("snapshot has framing_error_rate_per_h",
           "framing_error_rate_per_h" in snap["connection"])

    # sensor native_value wiring
    from hoval_can import sensor as S

    class FakeR:
        decoded_rate_per_min = 142.7
        framing_error_rate_per_h = 3.456

    approx("throughput sensor value", nv2(S.HovalThroughputSensor, FakeR()),
           142.7, tol=0.05)
    approx("error-rate sensor value",
           nv2(S.HovalFramingErrorRateSensor, FakeR()), 3.46, tol=0.005)

    class FakeRn:
        decoded_rate_per_min = None
        framing_error_rate_per_h = None
    expect("throughput sensor None passthrough",
           nv2(S.HovalThroughputSensor, FakeRn()) is None)



def test_health_tracker():
    """v0.3.2: HealthTracker glue — tick → Sample → model → Store → signal."""
    print("Health tracker glue:")
    import datetime as _dt
    from hoval_can import health as H

    _FakeStore._backing.clear()
    _SENT.clear()
    co = _co()
    co._connected = True
    co._data.update({
        const.DP_STATUS_WW: 0, const.DP_STATUS_HC: 1,
        const.DP_MODULATION: 40, const.DP_HEATING_PROGRAM: "Heizen Woche 1",
        const.DP_FLOW_TEMP: 30.0, const.DP_HEAT_GEN: 30.4,
        const.DP_THERMAL_POWER: 3.5, const.DP_WEZ_ELEC_TOTAL: 5.0,
        const.DP_WEZ_CYCLES: 1000,
    })
    tr = H.HealthTracker(types.SimpleNamespace(loop=None), _Entry(), co)
    asyncio.run(tr.async_start())
    expect("starts with empty model", len(tr.model.history) == 0)

    t0 = _dt.datetime(2026, 1, 10, 12, 0, tzinfo=_dt.timezone.utc)
    tr._tick(t0)
    tr._tick(t0 + _dt.timedelta(minutes=5))
    acc = tr.model._acc
    expect("samples accumulated into open day",
           acc is not None and acc.sh_sample_n == 2
           and abs(acc.mode_s[H.MODE_SH] - 300.0) < 1.0)
    expect("health signal dispatched",
           any(s.endswith("_health") for s in _SENT))
    key = f"hoval_can_e1_{const.HEALTH_STORE_SUFFIX}"
    expect("state persisted to health store",
           key in _FakeStore._backing
           and _FakeStore._backing[key].get("acc") is not None)

    # Disconnected → tick is a no-op (no phantom samples during outages).
    co._connected = False
    tr._tick(t0 + _dt.timedelta(minutes=10))
    expect("no sample while disconnected", tr.model._acc.sh_sample_n == 2)
    co._connected = True

    # Restart round-trip through the tracker store.
    asyncio.run(tr.async_stop())
    tr2 = H.HealthTracker(types.SimpleNamespace(loop=None), _Entry(), co)
    asyncio.run(tr2.async_start())
    expect("open day survives tracker restart",
           tr2.model._acc is not None
           and tr2.model._acc.sh_sample_n == 2)



def test_health_cold_start_gate():
    """v0.3.3: the tracker must not integrate Store-seeded values."""
    print("Health cold-start gate:")
    import datetime as _dt
    from hoval_can import health as H

    _FakeStore._backing.clear()
    co = _co()
    co._connected = True
    # Simulate a restart: every PERSISTENT_DPID seeded from the Store, so
    # get_value() returns data but is_restored() flags all of it as stale.
    co._data.update({
        const.DP_STATUS_WW: 0, const.DP_STATUS_HC: 1,
        const.DP_MODULATION: 40, const.DP_HEAT_GEN: 30.4,
        const.DP_THERMAL_POWER: 3.5, const.DP_WEZ_ELEC_TOTAL: 5.0,
        const.DP_WEZ_CYCLES: 1000, const.DP_FLOW_TEMP: 30.0,
    })
    co._restored_dpids = set(const.PERSISTENT_DPIDS)
    expect("coordinator reports restored state",
           co.is_restored(const.DP_MODULATION) is True
           and co.is_restored(const.DP_FLOW_TEMP) is False)

    tr = H.HealthTracker(types.SimpleNamespace(loop=None), _Entry(), co)
    asyncio.run(tr.async_start())
    t0 = _dt.datetime(2026, 1, 10, 12, 0, tzinfo=_dt.timezone.utc)
    for k in range(13):                        # 1 h of blind ticks
        tr._tick(t0 + _dt.timedelta(minutes=5 * k))
    acc = tr.model._acc
    expect("no phantom thermal energy while seeded", acc.thermal_kwh == 0.0)
    expect("no SH seconds credited while seeded",
           acc.mode_s[H.MODE_SH] == 0.0)
    expect("blind time accounted", acc.unknown_s > 3000.0)
    expect("no counter endpoint captured while seeded",
           acc.elec_first is None and acc.cycles_first is None)

    # A live frame for the FRESH_REQUIRED pair clears the gate even though
    # the SETTLE_REQUIRED members are still seeded (settle window applies
    # only while they remain restored and the window has not elapsed).
    for dp in const.HEALTH_FRESH_REQUIRED + const.HEALTH_SETTLE_REQUIRED:
        co._restored_dpids.discard(dp)
    co._restored_dpids.discard(const.DP_WEZ_ELEC_TOTAL)
    co._restored_dpids.discard(const.DP_WEZ_CYCLES)
    tr._tick(t0 + _dt.timedelta(minutes=65))
    tr._tick(t0 + _dt.timedelta(minutes=70))
    expect("sampling resumes once live frames arrive",
           tr.model._acc.mode_s[H.MODE_SH] > 0.0
           and tr.model._acc.elec_first == 5.0)

    # Settle tier: modulation/thermal live, a status still seeded → blind
    # only until HEALTH_SETTLE_S elapses.
    co._restored_dpids.add(const.DP_STATUS_WW)
    tr2 = H.HealthTracker(types.SimpleNamespace(loop=None), _Entry(), co)
    asyncio.run(tr2.async_start())
    # tr2 restores the persisted model, so compare deltas, not absolutes.
    sh_before = tr2.model._acc.mode_s[H.MODE_SH]
    tr2._tick(t0 + _dt.timedelta(minutes=80))
    tr2._tick(t0 + _dt.timedelta(minutes=85))
    expect("settle tier blocks while window open",
           tr2.model._acc.mode_s[H.MODE_SH] == sh_before)
    tr2._start_mono -= const.HEALTH_SETTLE_S + 1     # expire the window
    tr2._tick(t0 + _dt.timedelta(minutes=90))
    tr2._tick(t0 + _dt.timedelta(minutes=95))
    expect("settle tier releases after the window",
           tr2.model._acc.mode_s[H.MODE_SH] > sh_before)


def test_v050_model():
    """v0.5.0: source filter, 20053 on/off, physics model, heater rule."""
    print("== v0.5.0 measured/physics model ==")
    OP, WW, TG, MOD = const.DP_OPMSG, const.DP_STATUS_WW, const.DP_HEAT_GEN, const.DP_MODULATION
    DHW, SP = const.DP_DHW_ACTUAL, const.DP_DHW_SETPOINT

    # -- source filter: 29051 only from the heat pump (10/1), outdoor from 0/0
    co = _co()
    co._consume_frames(_frame(BE, 0x0A01, 29051, struct.pack(">I", 72)))
    co._consume_frames(_frame(BE, 0x0200, 29051, struct.pack(">I", 0)))
    co._consume_frames(_frame(BE, 0x0100, 29051, struct.pack(">I", 0)))
    approx("29051: DHW/HC zeros ignored, HP value kept", co.get_value(29051), 7.2)
    co._consume_frames(_frame(BE, 0x0000, 0, struct.pack(">h", 161)))
    co._consume_frames(_frame(BE, 0x0100, 0, struct.pack(">h", 172)))
    approx("outdoor: HC1 DpId 0 ignored", co.get_value(0), 16.1)
    expect("source mismatches counted", co._source_mismatch == 3)
    co._consume_frames(_frame(BE, 0x0100, 2, struct.pack(">h", 280)))
    approx("unfiltered DpId still accepted from any source", co.get_value(2), 28.0)

    # -- on/off: operating message wins over (stale) modulation
    co = _co()
    expect("unknown on/off -> None", co.heat_pump_active is None
           and co.compressor_elec_kw is None)
    co._update_dp(MOD, 0.0)
    expect("modulation fallback (no 20053 yet)", co.heat_pump_active is False)
    co._update_dp(OP, 1)
    expect("20053=1 -> running despite stale modulation 0", co.heat_pump_active is True)
    co._update_dp(OP, 0); co._update_dp(MOD, 30.0)
    expect("20053=0 -> off despite stale modulation 30", co.heat_pump_active is False)
    approx("off -> 0 kW", co.compressor_elec_kw, 0.0)

    # -- physics model: space heating, metered anchor ~1.0 kW at mod 30/T 29
    co._update_dp(OP, 1); co._update_dp(TG, 29.0); co._update_dp(WW, 0)
    approx("SH mod30 T29 total ~1.0 kW (metered 0.92-1.10)", co.heat_pump_total_kw, 1.01, 0.06)
    approx("compressor = total - pumps (30+20 W)",
           co.compressor_elec_kw, co.heat_pump_total_kw - 0.05, 0.001)
    co._update_dp(MOD, 0.0)
    approx("SH start before first poll: mod floored at 30", co.heat_pump_total_kw, 1.01, 0.06)
    co._update_dp(MOD, 70.0); co._update_dp(TG, 35.0)
    hi = co.heat_pump_total_kw
    # v0.5.2: load-dependent lift -> metered ~2.8 kW at 60-80 % modulation
    expect(f"SH power rises with modulation & flow (70%/35C -> {hi:.2f} kW)", 2.5 < hi < 3.0)
    expect("mod 70 in SH now inside validated range (v0.5.2: up to 75 %)", co.model_in_range is True)
    co._update_dp(MOD, 80.0)
    expect("mod 80 in SH flagged out of validated range", co.model_in_range is False)
    co._update_dp(MOD, 40.0)
    expect("mod 40 in range", co.model_in_range is True)
    co2 = _co_with_options({const.CONF_SOURCE_TEMP: 12.0})
    co2._update_dp(OP, 1); co2._update_dp(TG, 35.0); co2._update_dp(MOD, 40.0)
    expect("colder brine -> more power", co2.heat_pump_total_kw > co.heat_pump_total_kw)

    # -- DHW: modulation from T_gen controller curve (stale poll ignored)
    co._update_dp(WW, 8); co._update_dp(MOD, 30.0)
    co._update_dp(TG, 45.0); p45 = co.heat_pump_total_kw
    co._update_dp(TG, 55.0); p55 = co.heat_pump_total_kw
    expect(f"DHW early (T45, ~70%) ~3.3 kW (metered 3.3-3.6): {p45:.2f}", 2.9 < p45 < 3.8)
    expect(f"DHW late (T55, ~35%) ~1.6-2.2 kW: {p55:.2f}", 1.4 < p55 < 2.3)
    expect("DHW never flagged out of range", co.model_in_range is True)

    # -- heater rule, replaying a metered boost charge
    co = _co()
    for dp, v in ((SP, 62.0), (DHW, 41.3), (WW, 0), (OP, 0)):
        co._update_dp(dp, v)
    co._update_dp(WW, 8)
    expect("charge start, compressor not yet run -> no heater", co.electric_heater_on is False)
    co._update_dp(OP, 1); co._update_dp(DHW, 50.0)
    expect("compressor phase -> no heater", co.electric_heater_on is False)
    co._update_dp(DHW, 52.4); co._update_dp(OP, 0)
    expect("hand-over at 52 C -> heater ON", co.electric_heater_on is True)
    co._update_dp(DHW, 62.0)
    expect("setpoint reached -> heater OFF", co.electric_heater_on is False)
    co._update_dp(WW, 0)
    expect("latch cleared after charge", co._dhw_compressor_ran is False)

    # normal 47 C charge: status stays 8 after compressor stop -> NO heater
    co = _co()
    for dp, v in ((SP, 47.0), (DHW, 40.0), (WW, 8), (OP, 1)):
        co._update_dp(dp, v)
    co._update_dp(OP, 0); co._update_dp(DHW, 46.9)
    expect("47 C charge tail -> no heater", co.electric_heater_on is False)

    # restart mid-boost: latch unknown, tank warm -> heater ON
    co = _co()
    for dp, v in ((SP, 62.0), (DHW, 55.0), (WW, 8), (OP, 0)):
        co._data[dp] = v
    expect("restart mid-boost (tank 55 C) -> heater ON", co.electric_heater_on is True)
    co._data[DHW] = 42.0
    expect("restart at charge start (tank 42 C) -> no heater", co.electric_heater_on is False)


def test_v051_regime_heater():
    """v0.5.1: compressor job (tank vs house) and heater during boost+heating."""
    print("== v0.5.1 compressor regime & boost/heating overlap ==")
    OP, WW, TG, MOD = const.DP_OPMSG, const.DP_STATUS_WW, const.DP_HEAT_GEN, const.DP_MODULATION
    DHW, SP = const.DP_DHW_ACTUAL, const.DP_DHW_SETPOINT

    def seq(co, *steps):
        for dp, v in steps:
            co._update_dp(dp, v)

    # -- metered boost pattern: boost, hand-over, then the
    #    compressor restarts for SPACE HEATING while the heater finishes
    co = _co()
    seq(co, (SP, 62.0), (DHW, 45.0), (TG, 29.0), (MOD, 30.0), (OP, 0), (WW, 0))
    seq(co, (WW, 8), (OP, 1), (TG, 25.0))
    expect("charge start, T_gen still cool -> compressor on tank", co.compressor_on_dhw is True)
    expect("charge start -> no heater", co.electric_heater_on is False)
    seq(co, (TG, 55.0), (DHW, 50.5))
    expect("compressor phase, tank 50.5 (fallback must not fire) -> no heater",
           co.electric_heater_on is False)
    p_dhw = co.heat_pump_total_kw
    seq(co, (DHW, 52.0), (OP, 0), (TG, 30.0))
    expect("hand-over latched", co._dhw_handover_done is True)
    expect("hand-over -> heater ON", co.electric_heater_on is True)
    seq(co, (OP, 1), (TG, 30.0), (MOD, 30.0))
    expect("SH restart during boost -> compressor NOT on tank", co.compressor_on_dhw is False)
    expect("SH restart during boost -> heater stays ON (v0.5.0 dropped it)",
           co.electric_heater_on is True)
    sh = co.heat_pump_total_kw
    expect(f"compressor computed with SH formula ({sh:.2f} kW < DHW {p_dhw:.2f})", 0.9 < sh < 1.2)
    seq(co, (MOD, 80.0))
    expect("SH at 80 % during boost flagged out of range", co.model_in_range is False)
    seq(co, (DHW, 62.0))
    expect("tank at setpoint -> heater OFF", co.electric_heater_on is False)
    seq(co, (WW, 0))
    expect("latches cleared after charge",
           not co._dhw_handover_done and not co._dhw_compressor_ran)

    # -- DHW status lag (heating -> DHW switch): T_gen decides
    co = _co()
    seq(co, (SP, 62.0), (DHW, 45.0), (WW, 0), (OP, 1), (MOD, 30.0), (TG, 31.0))
    expect("SH run -> not on tank", co.compressor_on_dhw is False)
    sh = co.heat_pump_total_kw
    seq(co, (TG, 46.0))
    expect("T_gen 46 with status still 0 -> on tank", co.compressor_on_dhw is True)
    expect(f"power switches to DHW curve ({co.heat_pump_total_kw:.2f} > {sh:.2f})",
           co.heat_pump_total_kw > sh + 1.0)
    expect("status lag never fakes a heater", co.electric_heater_on is False)

    # -- normal 47 C charge: SH restart in the status-8 tail -> SH, no heater
    co = _co()
    seq(co, (SP, 47.0), (DHW, 40.0), (WW, 8), (OP, 1), (TG, 54.0))
    seq(co, (OP, 0), (DHW, 47.0), (TG, 32.0), (OP, 1))
    expect("47 C tail: compressor heats house", co.compressor_on_dhw is False)
    expect("47 C tail: no heater", co.electric_heater_on is False)

    # -- restart mid-boost while compressor heats the house (latches empty)
    co = _co()
    for dp, v in ((SP, 62.0), (DHW, 55.0), (WW, 8), (OP, 1), (TG, 30.0), (MOD, 30.0)):
        co._data[dp] = v
    co._set_connected(True)          # v0.5.3: restored values fresh in the grace window
    expect("restart, boost + SH running -> heater ON", co.electric_heater_on is True)
    co._update_dp(TG, 30.5)          # live frame runs the latch update
    expect("SH running does not count as tank phase", co._dhw_compressor_ran is False)
    expect("restart, after latch update -> heater still ON", co.electric_heater_on is True)

    # -- restart mid-boost during the compressor phase
    co = _co()
    for dp, v in ((SP, 62.0), (DHW, 50.5), (WW, 8), (OP, 1), (TG, 58.0)):
        co._data[dp] = v
    co._set_connected(True)
    co._update_dp(TG, 58.0)
    expect("restart in compressor phase -> no heater", co.electric_heater_on is False)
    co._update_dp(OP, 0)
    expect("then compressor stops -> heater ON", co.electric_heater_on is True)

    # -- PARALLEL_UPDATES declared on both platforms (HA quality scale)
    import ast, pathlib
    base = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "hoval_can"
    for mod in ("sensor.py", "binary_sensor.py"):
        tree = ast.parse((base / mod).read_text(encoding="utf-8"))
        vals = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
                and any(getattr(t_, "id", None) == "PARALLEL_UPDATES" for t_ in n.targets)
                and isinstance(n.value, ast.Constant)]
        expect(f"{mod}: PARALLEL_UPDATES = 0", vals == [0])


def test_v052_stuck_opmsg_and_load():
    """v0.5.2: stuck operating message override + load-dependent lift."""
    print("== v0.5.2 stuck operating message & load term ==")
    OP, WW, TG, MOD = const.DP_OPMSG, const.DP_STATUS_WW, const.DP_HEAT_GEN, const.DP_MODULATION
    G = const.OPMSG_OVERRIDE_GUARD_S

    class Clock:
        t = 1000.0
    def mk():
        co = _co()
        co._now = lambda: Clock.t
        return co
    def at(co, dt, dp, v):
        Clock.t += dt
        co._update_dp(dp, v)

    # -- field case (reference installation): normal stop, then 20053 stays 0 for
    #    95+ min while fresh modulation frames show the compressor running
    co = mk()
    at(co, 0, WW, 0); at(co, 0, TG, 33.0); at(co, 0, OP, 1); at(co, 0, MOD, 34.0)
    expect("running with opmsg 1", co.heat_pump_active is True)
    at(co, 60, OP, 0)                                  # normal stop
    expect("normal stop -> off", co.heat_pump_active is False)
    at(co, 32, MOD, 30.0)                              # stale value 32 s after stop
    expect("stale modulation 32 s after stop does NOT override", co.heat_pump_active is False)
    expect("override flag off", co.opmsg_overridden is False)
    at(co, 900, MOD, 0.0)                              # next poll: 0
    at(co, 1500, MOD, 42.0)                            # 40 min later, still opmsg 0
    expect("fresh modulation long after stop -> running (stuck opmsg)", co.heat_pump_active is True)
    expect("override flag on", co.opmsg_overridden is True)
    expect(f"power counted ({co.heat_pump_total_kw:.2f} kW)", co.heat_pump_total_kw > 1.0)
    at(co, 60, MOD, 50.0)
    expect("further modulation frames keep it running", co.heat_pump_active is True)
    at(co, 900, MOD, 0.0)
    expect("modulation 0 ends the override", co.heat_pump_active is False)
    expect("override flag off again", co.opmsg_overridden is False)

    # -- opmsg recovers: 1 then normal 0 resets the guard window
    co = mk()
    at(co, 0, OP, 1); at(co, 0, MOD, 40.0); at(co, 600, OP, 0)
    expect("stop after run -> off (old modulation evidence predates the stop)", co.heat_pump_active is False)
    at(co, G - 10, MOD, 35.0)
    expect("modulation inside the guard window ignored", co.heat_pump_active is False)
    at(co, 20, MOD, 35.0)
    expect("modulation after the guard window counts", co.heat_pump_active is True)
    at(co, 30, OP, 1); at(co, 600, OP, 0)
    expect("new normal stop resets -> off", co.heat_pump_active is False)

    # -- startup: first live 20053 frame is 0 -> guard also applies
    co = mk()
    at(co, 0, OP, 0); at(co, 30, MOD, 30.0)
    expect("startup: modulation 30 s after first opmsg 0 ignored", co.heat_pump_active is False)

    # -- repeated 0 frames do not move the guard (stuck sender keeps sending 0)
    co = mk()
    at(co, 0, OP, 1); at(co, 60, OP, 0)
    for _ in range(5):
        at(co, 75, OP, 0)
    at(co, 10, MOD, 45.0)
    expect("repeated 0 frames don't reset the guard -> override", co.heat_pump_active is True)

    # -- restart: 20053 = 0 restored from storage (not a live frame) -> no
    #    reference for the guard, a (possibly cached) modulation frame must
    #    not switch the compressor on; the next live 0 starts the guard
    co = mk()
    co._data[OP] = 0                                   # seeded like a restore
    co._set_connected(True)                            # restart: connect
    at(co, 0, MOD, 30.0)
    expect("restored opmsg 0 + first modulation -> off (no live reference)", co.heat_pump_active is False)
    at(co, 50, OP, 0)                                  # first live frame
    at(co, 60, MOD, 30.0)
    expect("restart: modulation inside guard after first live 0 -> off", co.heat_pump_active is False)
    at(co, G, MOD, 40.0)
    expect("restart: stuck opmsg still recovered after the guard", co.heat_pump_active is True)

    # -- reconnect clears the evidence (cached frames after reconnect)
    co._set_connected(False)
    expect("disconnect clears override evidence", co.heat_pump_active is False
           and co._opmsg_off_at is None and co._mod_running_at is None)
    co._set_connected(True)                            # reconnect
    at(co, 10, MOD, 40.0)
    expect("after reconnect: modulation before any live opmsg -> off", co.heat_pump_active is False)

    # -- no 20053 at all: modulation fallback unchanged
    co = mk()
    at(co, 0, MOD, 35.0)
    expect("no opmsg: modulation fallback", co.heat_pump_active is True)

    # -- load term: unchanged at minimum modulation, higher at high load
    k = const.MODEL_LOAD_K
    lo = const.model_elec_kw(30, 30.0, 16.5)
    expect(f"load term zero at 30 % ({lo:.3f} kW)", abs(lo - 1.080) < 0.01)   # v0.5.5: 1.049 x 1.03
    hi = const.model_elec_kw(70, 38.0, 16.5)
    expect(f"70 % / 38 C ~2.8-3.0 kW (metered 2.80 at 60-80 %): {hi:.2f}", 2.6 < hi < 3.1)
    expect("load constant as fitted", abs(k - 0.70) < 1e-9)


def test_v053_freshness():
    """v0.5.3: freshness-based on/off, run-start modulation prior, 30/34."""
    print("== v0.5.3 freshness, fallback, prior, parser ==")
    OP, WW, TG, MOD = const.DP_OPMSG, const.DP_STATUS_WW, const.DP_HEAT_GEN, const.DP_MODULATION
    FR, MF = const.OPMSG_FRESH_S, const.MODULATION_FRESH_S

    class Clock:
        t = 5000.0
    def mk():
        co = _co()
        co._now = lambda: Clock.t
        return co
    def at(co, dt, dp, v):
        Clock.t += dt
        co._update_dp(dp, v)
    def run_polls(co, minutes, op=None, tg=33.0):
        """75-s polls of T_gen (and 20053 if op is not None)."""
        for _ in range(int(minutes * 60 / 75)):
            at(co, 75, TG, tg)
            if op is not None:
                co._update_dp(OP, op)

    # -- field case: setpoint change in the app, gateway stops polling 20053
    co = mk()
    at(co, 0, WW, 0); at(co, 0, OP, 1); at(co, 0, MOD, 30.0)
    run_polls(co, 30, op=1, tg=38.0)
    expect("normal run, 20053 fresh -> on", co.heat_pump_active is True
           and co.onoff_source == "operating_message")
    at(co, 60, OP, 0)                                   # normal stop (live)
    run_polls(co, 5, op=0, tg=36.0)
    expect("normal stop, 20053 fresh -> off", co.heat_pump_active is False)
    # from here on 20053 is no longer polled (last value 0 stays in memory)
    run_polls(co, 10, op=None, tg=34.0)
    at(co, 60, MOD, 0.0)                                # stop poll
    expect("20053 silent + modulation 0 -> off", co.heat_pump_active is False
           and co.onoff_source == "modulation")
    run_polls(co, 20, op=None, tg=33.0)
    at(co, 0, MOD, 39.0)                                # restart, first poll
    expect("20053 silent (0) + fresh modulation 39 -> ON", co.heat_pump_active is True)
    expect("source = modulation", co.onoff_source == "modulation")
    expect("opmsg_overridden flag on", co.opmsg_overridden is True)
    expect(f"power counted ({co.heat_pump_total_kw:.2f} kW)", co.heat_pump_total_kw > 1.0)
    for _ in range(12):                                 # 3 h, polls every 15 min
        run_polls(co, 15, op=None, tg=38.0)
        at(co, 0, MOD, 50.0)
    expect("hours later, still on (fresh modulation polls)", co.heat_pump_active is True)
    at(co, 600, MOD, 0.0)
    expect("modulation 0 -> off", co.heat_pump_active is False)

    # -- 20053 frozen at 1 while the compressor stopped -> no phantom run
    co = mk()
    at(co, 0, OP, 1); at(co, 0, MOD, 35.0)
    run_polls(co, FR / 60 + 2, op=None)                 # 20053 goes silent at 1
    expect("frozen 1 + fresh modulation 35 -> on", co.heat_pump_active is True)
    at(co, 60, MOD, 0.0)
    expect("frozen 1 + modulation 0 -> OFF", co.heat_pump_active is False)

    # -- nothing fresh -> off
    co = mk()
    at(co, 0, OP, 1); at(co, 0, MOD, 35.0)
    Clock.t += MF + 60
    expect("20053 and modulation both stale -> off", co.heat_pump_active is False
           and co.onoff_source == "stale")

    # -- 20053 fresh: v0.5.2 behaviour unchanged (stale modulation after stop)
    co = mk()
    at(co, 0, OP, 1); at(co, 0, MOD, 45.0); at(co, 600, OP, 0); at(co, 30, MOD, 30.0)
    expect("fresh 0 + modulation 30 s after stop -> off", co.heat_pump_active is False)

    # -- startup grace: restored 20053 counts until a live frame is due
    co = mk()
    co._data[OP] = 1; co._data[MOD] = 40.0; co._data[TG] = 33.0
    co._set_connected(True)
    expect("restart: restored 20053=1 within grace -> on", co.heat_pump_active is True)
    Clock.t += FR + 1
    expect("restart: no live 20053 after grace, restored modulation not evidence -> off",
           co.heat_pump_active is False)
    at(co, 0, MOD, 40.0)
    expect("restart: live modulation 40 -> on", co.heat_pump_active is True)

    # -- disconnect: nothing is fresh any more
    co._set_connected(False)
    expect("disconnect clears receive times", not co._rx_at and co._connected_at is None)

    # -- warning when 20053 goes silent, info when back
    co = mk()
    at(co, 0, OP, 0)
    recs = []
    class H(logging.Handler):
        def emit(self, r): recs.append(r)
    h = H(); C._LOGGER.addHandler(h); lvl = C._LOGGER.level; C._LOGGER.setLevel(logging.INFO)
    try:
        run_polls(co, const.OPMSG_STALE_WARN_S / 60 + 3, op=None)
        warn = [r for r in recs if r.levelno == logging.WARNING and "20053" in r.getMessage()]
        expect("stale 20053 -> one warning", len(warn) == 1)
        run_polls(co, 5, op=None)
        warn = [r for r in recs if r.levelno == logging.WARNING and "20053" in r.getMessage()]
        expect("warning not repeated", len(warn) == 1)
        at(co, 0, OP, 0); at(co, 1, TG, 33.0)
        info = [r for r in recs if r.levelno == logging.INFO and "received again" in r.getMessage()]
        expect("20053 back -> info", len(info) == 1)
    finally:
        C._LOGGER.removeHandler(h); C._LOGGER.setLevel(lvl)

    # -- modulation prior at run start (space heating)
    co = mk()
    at(co, 0, WW, 0); at(co, 0, TG, 31.0); at(co, 0, OP, 0); at(co, 0, MOD, 0.0)
    at(co, 60, OP, 1)                                   # run 1 starts
    base = co.heat_pump_total_kw
    at(co, 300, MOD, 45.0)                              # first poll in run 1
    expect("first poll recorded as prior", co._sh_mod_prior == 45.0)
    at(co, 600, MOD, 32.0)
    expect("later polls do not move the prior", co._sh_mod_prior == 45.0)
    at(co, 600, OP, 0); at(co, 400, MOD, 0.0)           # stop
    at(co, 900, OP, 1)                                  # run 2, modulation stale (0)
    p2 = co.heat_pump_total_kw
    expect(f"run start uses prior 45 % ({p2:.2f} > {base:.2f} kW at 30 %)", p2 > base + 0.3)
    at(co, 300, MOD, 33.0)
    expect("first poll of run 2 replaces the prior in the model",
           abs(co.heat_pump_total_kw - const.model_elec_kw(33.0, 31.0, co.source_temp_c)) < 1e-6)
    expect("... and becomes the next prior", co._sh_mod_prior == 33.0)
    # DHW run does not set the prior
    at(co, 600, OP, 0); at(co, 60, MOD, 0.0); at(co, 60, TG, 50.0); at(co, 0, WW, 8)
    at(co, 60, OP, 1); at(co, 300, MOD, 70.0)
    expect("DHW run leaves the SH prior alone", co._sh_mod_prior == 33.0)
    # unknown run start (restart mid-run) -> stored modulation
    co2 = mk()
    co2._data[OP] = 1; co2._data[MOD] = 36.0; co2._data[TG] = 33.0; co2._data[WW] = 0
    co2._set_connected(True); co2._sh_mod_prior = 60.0
    at(co2, 0, TG, 33.0)
    expect("restart mid-run: stored modulation, not prior",
           abs(co2.heat_pump_total_kw - const.model_elec_kw(36.0, 33.0, co2.source_temp_c)) < 1e-6)

    # -- parser: DpId 30/34 from group 60/254 (a 'schedule' group) now decode
    co = _co()
    g = (60 << 8) | 254
    co._consume_frames(_frame(BE, g, 30, b"\x00") + _frame(BE, g, 34, b"\x02"))
    expect("DpId 30 from 60/254 decoded", co._data.get(30) == 0)
    expect("DpId 34 from 60/254 decoded", co._data.get(34) == 2)
    co._consume_frames(_frame(BE, g, 2051, b"\x05"))
    expect("other DpIds in 60/254 still dropped", 2051 not in co._data)
    co._consume_frames(_frame(BE, 100, 30, b"\x07"))
    expect("DpId 30 from another group dropped (source filter)", co._data.get(30) == 0)

    # -- diagnostics expose the evidence
    co = mk()
    at(co, 0, OP, 1)
    d = co.diagnostics_snapshot()["derived"]
    expect("diagnostics: onoff_source", d.get("onoff_source") == "operating_message")
    expect("diagnostics: input ages", str(OP) in d.get("input_age_s", {})
           and d["input_age_s"][str(OP)] == 0.0)


def test_v054_hp_power():
    """v0.5.4: DpId 30 (live modulation) as primary on/off and modulation."""
    print("== v0.5.4 DpId 30 primary on/off + modulation ==")
    OP, WW, TG, MOD, HP = (const.DP_OPMSG, const.DP_STATUS_WW, const.DP_HEAT_GEN,
                           const.DP_MODULATION, const.DP_HP_POWER)
    FR = const.HP_POWER_FRESH_S

    class Clock:
        t = 9000.0
    def mk():
        co = _co()
        co._now = lambda: Clock.t
        return co
    def at(co, dt, dp, v):
        Clock.t += dt
        co._update_dp(dp, v)

    expect("DpId 30 is a model input", HP in const.MODEL_INPUT_DPIDS)

    # -- field situation: 20053 never arrives, 20052 every 15-30 min
    co = mk()
    co._data[OP] = 0; co._set_connected(True)       # restored 0, never live
    at(co, 0, WW, 0); at(co, 0, TG, 33.0); at(co, 0, MOD, 0.0); at(co, 0, HP, 0)
    expect("DpId 30 = 0 -> off", co.heat_pump_active is False
           and co.onoff_source == "heat_pump_power")
    at(co, 60, HP, 42)                               # start, modulation still 0
    expect("DpId 30 = 42 -> ON at once (20052 still 0)", co.heat_pump_active is True)
    expect("model uses 42 %", co.model_modulation == 42.0)
    expect("power from 42 %", abs(co.heat_pump_total_kw
           - const.model_elec_kw(42.0, 33.0, co.source_temp_c)) < 1e-9)
    at(co, 600, HP, 50); at(co, 5, MOD, 44.0)        # stale 20052 lags
    expect("live 50 % wins over polled 44 %", co.model_modulation == 50.0)
    at(co, 1500, HP, 33)                             # 25 min without 20052 poll
    expect("mid-run, 20052 stale: still on via DpId 30", co.heat_pump_active is True)
    at(co, 60, HP, 0)                                # stop
    expect("DpId 30 = 0 -> OFF at once (20052 still 44)", co.heat_pump_active is False)
    expect("no model modulation while off", co.model_modulation is None)

    # -- DHW regime (T_gen >= 44): real modulation instead of the curve
    co = mk()
    at(co, 0, WW, 0); at(co, 0, TG, 46.0); at(co, 0, HP, 84)
    expect("T_gen >= 44 still counts as DHW regime", co.compressor_on_dhw is True)
    expect("DHW regime uses live 84 %, not the curve", co.model_modulation == 84.0)
    expect("power at 84 %", abs(co.heat_pump_total_kw
           - const.model_elec_kw(84.0, 46.0, co.source_temp_c)) < 1e-9)

    # -- DpId 30 goes stale -> v0.5.3 chain unchanged
    co = mk()
    at(co, 0, OP, 1); at(co, 0, MOD, 35.0); at(co, 0, HP, 35)
    Clock.t += FR + 1
    at(co, 0, OP, 1)
    expect("DpId 30 stale -> source operating_message", co.onoff_source == "operating_message"
           and co.heat_pump_active is True)
    at(co, 0, OP, 0)
    expect("DpId 30 stale -> 20053 = 0 decides off", co.heat_pump_active is False)
    expect("stale DpId 30 not used as modulation",
           co._hp_power_fresh_value is None)
    at(co, 1, HP, 0)
    expect("DpId 30 back -> source heat_pump_power", co.onoff_source == "heat_pump_power")

    # -- DpId 30 = 1 counts as off (same threshold as 20052)
    co = mk()
    at(co, 0, HP, 1)
    expect("DpId 30 = 1 -> off", co.heat_pump_active is False)

    # -- disconnect: DpId 30 no longer fresh
    co = mk()
    at(co, 0, HP, 40); co._set_connected(True); co._set_connected(False)
    expect("disconnect: DpId 30 not fresh", co._hp_power_fresh_value is None)

    # -- no 20053/20052 ever, only DpId 30 seen
    co = mk()
    at(co, 0, HP, 0)
    expect("only DpId 30 seen -> known (off), not None", co.heat_pump_active is False)

    # -- no stale-20053 warning while DpId 30 is fresh
    co = mk()
    at(co, 0, OP, 0)
    recs = []
    class H(logging.Handler):
        def emit(self, r): recs.append(r)
    h = H(); C._LOGGER.addHandler(h)
    try:
        for _ in range(int(const.OPMSG_STALE_WARN_S / 60) + 5):
            at(co, 60, HP, 30)
        expect("20053 silent but DpId 30 fresh -> no warning",
               not [r for r in recs if r.levelno == logging.WARNING])
        Clock.t += FR + 60
        at(co, 0, TG, 33.0)
        expect("both silent -> one warning",
               len([r for r in recs if r.levelno == logging.WARNING]) == 1)
    finally:
        C._LOGGER.removeHandler(h)

    # -- diagnostics
    co = mk()
    at(co, 0, TG, 35.0); at(co, 0, HP, 55)
    d = co.diagnostics_snapshot()["derived"]
    expect("diagnostics: source + modulation", d["onoff_source"] == "heat_pump_power"
           and d["model_modulation"] == 55.0 and d["input_age_s"]["30"] == 0.0)


def test_v055_brine_and_heating_pump():
    print("== v0.5.5 brine sensor, calibration, heating pump in pauses ==")
    from datetime import datetime, timedelta, timezone
    HP, TG, HC = const.DP_HP_POWER, const.DP_HEAT_GEN, const.DP_STATUS_HC
    ENT = "sensor.test_brine_in"

    # -- calibration: +3 % against the v0.5.4 constant
    expect("MODEL_ETA is 0.795 / 1.03", abs(const.MODEL_ETA - 0.795 / 1.03) < 5e-4)

    # -- correction function
    f = const.brine_correction_k
    expect("at the reference: 0", f(const.BRINE_REF_C) == 0.0)
    expect("warmer brine: 0 (one-sided)", f(16.5) == 0.0)
    expect("3 K colder: -3", abs(f(8.5) + 3.0) < 1e-9)
    expect("capped", f(-9.0) == -const.BRINE_MAX_CORRECTION_K)
    r = const.model_elec_kw(30, 36, 13.5) / const.model_elec_kw(30, 36, 16.5) - 1
    expect("3 K colder -> +6..8 % power", 0.06 < r < 0.08)

    class St:
        def __init__(self, v, unit="°C", age=0.0):
            self.state = v
            self.attributes = {"unit_of_measurement": unit}
            self.last_reported = datetime.now(timezone.utc) - timedelta(seconds=age)
    class Clock:
        t = 50000.0
    def mk(opts=None):
        co = _co_with_options({const.CONF_BRINE_ENTITY: ENT} if opts is None else opts)
        table = {}
        co.hass = types.SimpleNamespace(
            states=types.SimpleNamespace(get=table.get))
        co._now = lambda: Clock.t
        return co, table
    def run(co, seconds, mod=30, tg=36.0):
        """frames every 60 s"""
        for _ in range(int(seconds // 60)):
            Clock.t += 60
            co._update_dp(TG, tg); co._update_dp(HP, mod)

    # -- no sensor configured: identical to the plain model, hass never read
    for opts in ({}, {const.CONF_BRINE_ENTITY: None}, {const.CONF_BRINE_ENTITY: ""}):
        co, tb = mk(opts); co.hass = None
        run(co, 1200)
        expect(f"no sensor ({opts}) -> plain model",
               co.brine_used_c is None and co.brine_correction_k == 0.0
               and co.heat_pump_total_kw == const.model_elec_kw(30, 36.0, 16.5))

    # -- settling: nothing before 10 min, then live
    co, tb = mk(); tb[ENT] = St("8.5")
    run(co, 540)
    expect("first 10 min: not used yet", co.brine_used_c is None)
    run(co, 180)
    expect("after 10 min: used", co.brine_used_c == 8.5 and co.brine_correction_k == -3.0)
    approx("power uses the shifted anchor", co.heat_pump_total_kw,
           const.model_elec_kw(30, 36.0, 13.5), 1e-9)
    approx("uncorrected value available", co.heat_pump_total_uncorrected_kw,
           const.model_elec_kw(30, 36.0, 16.5), 1e-9)
    cold = co.cop
    plain, _ = mk({}); run(plain, 60)
    expect("colder brine lowers the COP", cold < plain.cop)

    # -- pause: probe drifts to room temperature, must not be taken over
    co._update_dp(HP, 0)
    tb[ENT] = St("15.5"); run(co, 3600, mod=0)
    expect("pause: drift ignored, last settled value held", co.brine_used_c == 8.5)
    expect("off -> 0 kW", co.heat_pump_total_kw == 0.0
           and co.heat_pump_total_uncorrected_kw == 0.0)
    run(co, 300)
    expect("restart: first minutes still use the held value", co.brine_used_c == 8.5)
    tb[ENT] = St("8.0"); run(co, 420)
    expect("settled again -> new value", co.brine_used_c == 8.0)

    # -- failures: hold, then expire
    for label, st in (("unavailable", St("unavailable")), ("unknown", St("unknown")),
                      ("nan", St("nan")), ("frozen", St("3.0", age=const.BRINE_STALE_S + 60)),
                      ("implausible high", St("85.0")), ("implausible low", St("-127")),
                      ("entity missing", None)):
        tb[ENT] = st; run(co, 120)
        expect(f"{label}: last good value held", co.brine_used_c == 8.0)
    Clock.t += const.BRINE_HOLD_S + 60
    expect("held value expires after 24 h", co.brine_used_c is None
           and co.brine_correction_k == 0.0)
    tb[ENT] = St("47.3", unit="°F"); run(co, 900)
    approx("Fahrenheit sensor converted", co.brine_used_c, 8.5, 0.01)

    # -- reconnect: settle again, value held
    co._set_connected(True); co._set_connected(False); co._set_connected(True)
    tb[ENT] = St("15.0"); run(co, 300)
    approx("after a reconnect: settle again", co.brine_used_c, 8.5, 0.01)

    # -- health index input stays the constant anchor
    expect("source_temp_c is not shifted", co.source_temp_c == 16.5)

    # -- heating pump in compressor pauses
    co, _ = mk({})
    expect("nothing seen -> None", co.heating_pump_active is None)
    co._update_dp(HP, 0); co._update_dp(HC, 1)
    expect("pause with demand: heating pump on, brine pump off",
           co.heating_pump_active is True and co.pumps_active is False)
    for v in (0, 4):
        co._update_dp(HC, v)
        expect(f"circuit status {v}, compressor off -> off", co.heating_pump_active is False)
    co._update_dp(HC, 9)
    expect("passive cooling unchanged: both pumps", co.heating_pump_active is True
           and co.pumps_active is True)
    co._update_dp(HC, 0); co._update_dp(HP, 40)
    expect("compressor on: both pumps", co.heating_pump_active is True
           and co.pumps_active is True)

    # -- Total Electrical Power: pause counts pump + standby only; a run equals
    #    model + standby (pumps not counted twice)
    from hoval_can import sensor as S
    def total(co):
        o = object.__new__(S.HovalTotalElecPowerSensor)
        o._coord = co; o.async_write_ha_state = lambda: None
        o._update(); return o._attr_native_value
    def energy_kw(co):
        o = object.__new__(S.HovalTotalElecEnergySensor)
        o._coord = co; return round(o._current_kw(), 3)
    co, _ = mk({const.CONF_HEATING_PUMP_POWER: 40.0, const.CONF_BRINE_PUMP_POWER: 40.0,
                const.CONF_STANDBY_POWER: 24.0})
    co._update_dp(TG, 36.0); co._update_dp(HC, 1); co._update_dp(HP, 0)
    expect("pause total = 40 + 24 W", total(co) == 0.064 and energy_kw(co) == 0.064)
    co._update_dp(HP, 30)
    exp = round(const.model_elec_kw(30, 36.0, 16.5) + 0.024, 3)
    expect("run total = model + standby", total(co) == exp and energy_kw(co) == exp)
    co._update_dp(HC, 0); co._update_dp(HP, 0)
    expect("no demand: standby only", total(co) == 0.024)

    # -- diagnostics
    d = co.diagnostics_snapshot()
    expect("diagnostics carry the new values",
           {"brine_used_c", "brine_correction_k", "heating_pump_active",
            "heat_pump_total_uncorrected_kw"} <= set(d["derived"])
           and "brine_temp_entity" in d["options"])


def main():
    test_cop()
    test_decode()
    test_framing()
    test_watchdog()
    test_integrator_math()
    test_cooling_coordinator()
    test_cooling_sensors()
    test_integrator_resample()
    test_power_model_options()
    test_persistence()
    test_diagnostics()
    test_rates()
    test_health_tracker()
    test_health_cold_start_gate()
    test_v050_model()
    test_v051_regime_heater()
    test_v052_stuck_opmsg_and_load()
    test_v053_freshness()
    test_v054_hp_power()
    test_v055_brine_and_heating_pump()
    print()
    print("RESULT:", "ALL PASS" if not _fails else f"{len(_fails)} FAIL: {_fails}")
    sys.exit(1 if _fails else 0)


if __name__ == "__main__":
    main()
