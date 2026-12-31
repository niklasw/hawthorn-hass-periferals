from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from hpadvisor.charge import (
    ChargeController,
    FrontTracker,
    Model,
    heat_load_kw,
    plan,
    radiator_need,
    usable_kwh,
)
from hpadvisor.config import ChargeConfig, FrostConfig
from hpadvisor.heishamon import HeatPumpState
from hpadvisor.prices import Slot
from hpadvisor.tank import TankConfig, TankSnapshot

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)  # 13:00 local
QUARTER = timedelta(minutes=15)
CFG = ChargeConfig(hp_heat_kw=6.0, load_kw_per_k=0.27)  # fixed: the scenarios below assume these
TANK = TankConfig()  # 750 l, 180 cm, layers at 30/95/130/161 cm
LITRE_CM = 750 / 180
KWH = 4.186 / 3600


def snap(t030: float, t095: float, t130: float, t161: float, ret: float = 34.0) -> TankSnapshot:
    layers: dict[str, float | None] = {"t030": t030, "t095": t095, "t130": t130, "t161": t161}
    return TankSnapshot(layers, {"radiator_return": ret}, None)


def slots(prices: list[float], start: datetime = NOW) -> list[Slot]:
    return [Slot(start + i * QUARTER, start + (i + 1) * QUARTER, p) for i, p in enumerate(prices)]


def model(tank: TankSnapshot, outdoor: float = 0.0, cfg: ChargeConfig = CFG) -> Model:
    m = Model.build(cfg, TANK, tank, outdoor)
    assert m is not None
    return m


# --- the model -------------------------------------------------------------------


def test_radiator_curve_and_load() -> None:
    assert radiator_need(CFG, -20) == 45
    assert radiator_need(CFG, -15) == 45
    assert radiator_need(CFG, 0) == 37.5
    assert radiator_need(CFG, 20) == 30
    assert heat_load_kw(CFG, 0.5) == pytest.approx(4.455)  # 0.27 x 16.5
    assert heat_load_kw(CFG, 25) == 0


def test_usable_heat_is_below_the_draw_point_down_to_the_front() -> None:
    layers: dict[str, float | None] = {"t030": 36.0, "t095": 49.8, "t130": 54.6, "t161": 55.1}
    got = usable_kwh(TANK, layers, need=39.5, return_temp=34.5, draw_cm=126)
    # t130 slice from 112.5 cm up to the draw point, the whole t095 slice; t030 is behind
    # the front (36 < 39.5), and t161 is above the draw point.
    expected = (13.5 * (54.6 - 34.5) + 50 * (49.8 - 34.5)) * LITRE_CM * KWH
    assert got == pytest.approx(expected)
    layers["t130"] = 39.0  # the front has reached the draw point: nothing left
    assert usable_kwh(TANK, layers, need=39.5, return_temp=34.5, draw_cm=126) == 0
    layers["t095"] = None
    layers["t130"] = 50.0
    assert usable_kwh(TANK, layers, need=39.5, return_temp=34.5, draw_cm=126) is None


def test_model_needs_the_layers() -> None:
    tank = snap(36, 49.8, 54.6, 55.1)
    m = model(tank)
    assert m.need == 39.5  # 37.5 + 2 margin
    assert m.return_temp == 34.0
    assert m.full_kwh > m.usable_kwh > 0
    tank.layers["t161"] = None
    assert Model.build(CFG, TANK, tank, 0.0) is None
    no_return = TankSnapshot({"t030": 40, "t095": 50, "t130": 55, "t161": 55}, {}, None)
    assert model(no_return).return_temp == CFG.radiator_return_fallback


# --- the planner -----------------------------------------------------------------


def test_full_tank_on_a_mild_day_needs_nothing() -> None:
    # Over 12 h: radiators use ~10 of the ~12 kWh, the top cools 6 K at 0.5 K/h.
    cfg = ChargeConfig(dhw_cooling_rate=0.5, horizon_hours=12)
    m = model(snap(50, 54, 55, 55), outdoor=14, cfg=cfg)
    p = plan(NOW, m, slots([100.0] * 96), cfg)
    assert not p.on_now
    assert p.runs == ()
    assert p.hours_left is None


def test_runs_in_the_cheapest_hours_before_the_tank_runs_out() -> None:
    m = model(snap(40, 50, 55, 55), outdoor=5)
    prices = [300.0] * 96
    prices[8:16] = [50.0] * 8  # 15:00-17:00 local is cheap
    p = plan(NOW, m, slots(prices), CFG)
    assert p.hours_left is not None
    assert 2 <= p.hours_left < 8
    assert not p.on_now
    # All of the cheap hours; longer if that saves a start later.
    first = p.runs[0]
    assert NOW + 4 * QUARTER <= first.start <= NOW + 8 * QUARTER
    assert first.end >= NOW + 16 * QUARTER


def test_a_full_tank_is_not_held_full() -> None:
    # Cheap now and dear later, but the tank is full: running now would only idle the
    # compressor and mix the tank. It charges again once there is room.
    m = model(snap(55, 55, 55, 55), outdoor=0)
    prices = [10.0] * 8 + [300.0] * 88
    p = plan(NOW, m, slots(prices), CFG)
    assert not p.on_now
    assert p.runs[0].start > NOW


def test_no_charging_when_full_and_prices_flat() -> None:
    m = model(snap(55, 55, 55, 55), outdoor=0)
    p = plan(NOW, m, slots([100.0] * 96), CFG)
    assert not p.on_now  # ties go to the later step: run when needed, not now


def test_urgent_runs_now_even_in_the_minimum_off_time() -> None:
    m = model(snap(35, 38, 41, 47), outdoor=0)  # top below dhw_min
    p = plan(NOW, m, slots([300.0] * 96), CFG, no_start_before=NOW + timedelta(minutes=30))
    assert p.urgent
    assert p.on_now


def test_minimum_off_time_delays_a_start() -> None:
    m = model(snap(40, 50, 55, 55), outdoor=0)
    p = plan(NOW, m, slots([100.0] * 96), CFG, no_start_before=NOW + timedelta(minutes=45))
    assert not p.on_now
    assert p.runs[0].start >= NOW + timedelta(minutes=45)


def test_minimum_run_and_off_times_shape_the_runs() -> None:
    m = model(snap(40, 50, 55, 55), outdoor=5)
    prices = [300.0, 10.0] * 48  # every other quarter cheap: no 15-minute flapping
    p = plan(NOW, m, slots(prices), CFG)
    horizon_end = NOW + timedelta(hours=CFG.horizon_hours)
    for r in p.runs:
        if r.end < horizon_end:  # one cut off by the horizon grows in later plans
            assert r.end - r.start >= timedelta(minutes=45)
    for a, b in zip(p.runs, p.runs[1:], strict=False):
        assert b.start - a.end >= timedelta(minutes=45)


def test_a_run_in_progress_keeps_its_minimum() -> None:
    m = model(snap(55, 55, 55, 55), outdoor=10)  # full: the plan alone would stop
    p = plan(NOW, m, slots([100.0] * 96), CFG, must_run_until=NOW + timedelta(minutes=20))
    assert p.on_now
    assert p.runs[0].end <= NOW + timedelta(minutes=30)


def test_cold_weather_cannot_keep_up() -> None:
    cfg = ChargeConfig(hp_heat_kw=3.0)  # less than the load at -15
    m = model(snap(40, 46, 50, 52), outdoor=-15, cfg=cfg)
    p = plan(NOW, m, slots([100.0] * 96), cfg)
    assert p.on_now
    assert p.unmet


def test_without_prices_it_runs_at_the_last_moment() -> None:
    m = model(snap(40, 50, 55, 55), outdoor=5)
    p = plan(NOW, m, [], CFG)
    assert p.hours_left is not None
    assert not p.on_now
    assert p.runs[0].start == pytest.approx(NOW + timedelta(hours=p.hours_left), abs=QUARTER)


# --- the controller --------------------------------------------------------------


def controller(frost: FrostConfig | None = None) -> ChargeController:
    return ChargeController(CFG, frost or FrostConfig(), TANK)


def test_missing_sensors_leave_the_heat_pump_on() -> None:
    c = controller()
    tank = snap(40, 50, 55, 55)
    tank.layers["t095"] = None
    d = c.step(NOW, tank, 0.0, [])
    assert d.on
    assert "missing" in d.reason


def test_controller_keeps_the_minimum_times() -> None:
    c = controller()
    cheap_now = [10.0] * 8 + [300.0] * 88
    d = c.step(NOW, snap(40, 50, 55, 55), 0.0, slots(cheap_now))
    assert d.on
    assert d.reason == "planned run"
    # The tank is suddenly full: it still runs out its 45 minutes.
    later = NOW + timedelta(minutes=20)
    d = c.step(later, snap(55, 55, 55, 55), 10.0, slots(cheap_now))
    assert d.on
    assert d.reason == "minimum run time"
    d = c.step(NOW + timedelta(minutes=50), snap(55, 55, 55, 55), 10.0, slots(cheap_now))
    assert not d.on


def test_boost_runs_regardless_of_price() -> None:
    c = controller()
    c.request_boost()
    d = c.step(NOW, snap(55, 55, 55, 55), 10.0, slots([500.0] * 96))
    assert d.on
    assert d.reason == "manual boost"
    d = c.step(NOW + timedelta(minutes=30), snap(55, 55, 55, 55), 10.0, slots([500.0] * 96))
    assert d.on  # minimum run time


def test_frost_guard_is_opt_in() -> None:
    full, mild = snap(55, 55, 55, 55), 10.0
    off = controller()
    assert not off.step(NOW, full, mild, [], HeatPumpState(inlet_temp=6.0)).on  # disabled: nothing

    c = controller(FrostConfig(enabled=True))
    d = c.step(NOW, full, mild, [], HeatPumpState(inlet_temp=6.0))
    assert d.on
    assert d.reason.startswith("frost guard: inlet")

    # A 12 kW unit keeps up at -12 °C, so only the guard starts it.
    big = ChargeConfig(hp_heat_kw=12.0)
    c = ChargeController(big, FrostConfig(enabled=True), TANK)
    assert not c.step(NOW, full, -12.0, []).on
    d = c.step(NOW + timedelta(hours=2), full, -12.0, [])
    assert d.on
    assert d.reason.startswith("frost guard: off 2.0 h")


def test_a_run_ends_when_the_tank_is_full() -> None:
    c = controller()
    cheap = slots([10.0] * 96)
    on = HeatPumpState(on=True)
    assert c.step(NOW, snap(35, 36, 42, 52), 0.0, cheap).on
    full = snap(54.5, 55.5, 55.5, 55.8)
    assert c.step(NOW + timedelta(minutes=40), full, 0.0, cheap, on).on  # minimum run time
    d = c.step(NOW + timedelta(minutes=50), full, 0.0, cheap, on)
    assert not d.on
    assert d.reason == "tank full"


def test_each_start_costs() -> None:
    m = model(snap(35, 36, 50, 52), outdoor=0, cfg=CFG)
    zigzag = slots([200.0, 200.0, 200.0, 200.0, 150.0, 150.0, 150.0, 150.0] * 12)
    free = plan(NOW, m, zigzag, replace(CFG, start_cost=0.0))
    dear = plan(NOW, m, zigzag, replace(CFG, start_cost=500.0))
    assert len(dear.runs) < len(free.runs)


def test_a_run_goes_on_rather_than_start_again() -> None:
    # The start is paid for: with flat prices a run fills the tank before it stops.
    tank = snap(44, 45, 46, 50)
    flat = slots([100.0] * 96)
    assert plan(NOW, model(tank), flat, CFG, running=True).on_now
    assert not plan(NOW, model(tank), flat, CFG).on_now


# --- the front between the sensors -------------------------------------------------


def track(
    f: FrontTracker, minutes: int, t: tuple[float, float, float], *, off: bool = True
) -> None:
    f.update(
        NOW + timedelta(minutes=minutes),
        TANK,
        {"t030": t[0], "t095": t[1], "t130": t[2], "t161": 52.0},
        off=off,
        need=39.5,
        return_temp=35.0,
        load_kw=3.0,
        draw_cm=126.0,
    )


def test_the_front_moves_between_the_sensors() -> None:
    f = FrontTracker(pace=1.0)
    track(f, 0, (52, 52, 52))
    assert f.cm == 0
    track(f, 20, (36, 52, 52))
    assert f.cm == 30
    track(f, 50, (35, 52, 52))
    speed = 3.0 / (LITRE_CM * KWH * 17) / 60  # cm per minute: ~0.6
    assert f.cm == pytest.approx(30 + 30 * speed)
    # It reaches t095 later than that says: the front is slower.
    late = 20 + round(65 / speed / 0.8)
    track(f, late, (35, 36, 52))
    assert f.cm == 95
    assert f.pace == pytest.approx(0.94, abs=0.01)  # part of the way from 1 to 0.8
    # It stops at the draw point while the sensor there is still hot.
    track(f, late + 600, (35, 35, 52))
    assert f.cm == 126
    track(f, late + 610, (50, 50, 50), off=False)
    assert f.cm is None


def test_usable_heat_follows_the_front() -> None:
    layers: dict[str, float | None] = {"t030": 35.0, "t095": 52.0, "t130": 52.0, "t161": 52.0}

    def usable(front: float | None) -> float:
        got = usable_kwh(TANK, layers, need=39.5, return_temp=35, draw_cm=126, front_cm=front)
        assert got is not None
        return got

    per_cm = LITRE_CM * KWH * 17
    assert usable(40) == pytest.approx(86 * per_cm)
    assert usable(90) == pytest.approx(36 * per_cm)
    assert usable(None) == pytest.approx(63.5 * per_cm)  # halfway between t030 and t095
    layers["t095"] = 35.0
    assert usable(100) == pytest.approx(26 * per_cm)
    assert usable(122) == pytest.approx(4 * per_cm)


def test_a_run_does_not_stop_at_lukewarm() -> None:
    # Mixed to 38 °C: heat, but none the radiators can use (39.5).
    tank = snap(38, 38, 38, 50, ret=35)
    m = Model.build(CFG, TANK, tank, 0.0, running=True)
    assert m is not None
    assert 0 < m.usable_kwh < m.lukewarm_kwh
    dear_now = slots([400.0] * 4 + [100.0] * 92)
    assert plan(NOW, m, dear_now, CFG, running=True).on_now
    assert model(tank).usable_kwh == 0  # switched off, it is of no use


# --- the dry run --------------------------------------------------------------------


def test_a_dry_run_follows_the_real_heat_pump() -> None:
    c = ChargeController(CFG, FrostConfig(), TANK, follow=True)
    cheap = slots([10.0] * 8 + [300.0] * 88)
    tank = snap(40, 50, 55, 55)
    off, on = HeatPumpState(on=False), HeatPumpState(on=True)
    assert c.step(NOW, tank, 0.0, cheap, off).on is False  # minimum off time from the first look
    later = NOW + timedelta(minutes=50)
    assert c.step(later, tank, 0.0, cheap, off).on  # it would start now ...
    assert c.running is False  # ... but nothing starts
    d = c.step(later + timedelta(minutes=30), tank, 0.0, cheap, off)
    assert d.on
    assert d.reason == "planned run"  # no "tank full", no minimum run time
    c.step(later + timedelta(minutes=40), tank, 0.0, cheap, on)
    assert c.running is True
    assert c.changed_at == later + timedelta(minutes=40)
