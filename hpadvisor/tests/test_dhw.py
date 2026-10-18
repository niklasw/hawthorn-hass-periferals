from datetime import UTC, datetime, timedelta

from hpadvisor.config import DhwConfig
from hpadvisor.dhw import DhwController, plan_run
from hpadvisor.prices import Slot, average_price

NOW = datetime(2026, 10, 18, 10, 0, tzinfo=UTC)
H = timedelta(hours=1)
CFG = DhwConfig()  # min 40, boost 50, cooling 2 °C/h, heating 10 °C/h, min_reheat 5


def hourly(*prices: float, start: datetime = NOW) -> list[Slot]:
    return [Slot(start + i * H, start + (i + 1) * H, p) for i, p in enumerate(prices)]


def test_average_price_weights_partial_slots() -> None:
    slots = hourly(10, 20)
    assert average_price(slots, NOW + H / 2, NOW + 3 * H / 2) == 15
    assert average_price(slots, NOW + H, NOW + 3 * H) is None  # not covered


def test_picks_cheapest_start_between_earliest_and_deadline() -> None:
    # Tank 50 °C: may reheat from 2.5 h (45 °C), must by 5 h (40 °C).
    slots = hourly(1, 1, 90, 30, 90, 90, 90, 90)
    plan = plan_run(NOW, 50, slots, CFG)
    assert plan.deadline == NOW + 5 * H
    assert plan.start == NOW + 3 * H  # the 30 öre hour, not the cheaper ones before 2.5 h
    assert plan.avg_price == 30


def test_run_length_follows_temperature_rise() -> None:
    plan = plan_run(NOW, 45, hourly(*[50] * 6), CFG)  # 45 -> 50 at 10 °C/h
    assert plan.start == NOW
    assert plan.end - plan.start == H / 2


def test_below_minimum_heats_now() -> None:
    plan = plan_run(NOW, 38, hourly(500, 1, 1), CFG)
    assert plan.start == NOW
    assert plan.reason == "tank below minimum"


def test_without_prices_heats_at_deadline() -> None:
    plan = plan_run(NOW, 46, [], CFG)
    assert plan.start == plan.deadline == NOW + 3 * H
    assert plan.avg_price is None


def test_controller_run_lifecycle() -> None:
    c = DhwController(CFG)
    slots = hourly(*[50] * 12)
    assert c.step(NOW, 44, slots).heating  # below boost - min_reheat, flat price: now
    assert c.step(NOW + timedelta(minutes=10), 47, slots).heating
    done = c.step(NOW + timedelta(minutes=20), 49.6, slots)
    assert not done.heating
    assert done.reason == "boost temperature reached"
    later = c.step(NOW + timedelta(minutes=21), 49.6, slots)
    assert not later.heating
    assert later.plan is not None
    assert later.plan.start > NOW + H


def test_controller_safety_stops() -> None:
    c = DhwController(CFG)
    slots = hourly(*[50] * 12)
    assert c.step(NOW, 44, slots).heating
    assert c.step(NOW + 2 * H, 45, slots).reason == "max run time reached"

    assert c.step(NOW + 3 * H, 41, slots).heating
    stale = c.step(NOW + 3 * H + timedelta(minutes=1), None, slots)
    assert not stale.heating
    assert not c.heating


def test_manual_boost_ignores_price() -> None:
    c = DhwController(CFG)
    assert not c.step(NOW, 49, hourly(*[50] * 12)).heating
    c.request_boost()
    assert c.step(NOW, 49, hourly(*[50] * 12)).reason == "manual boost"
