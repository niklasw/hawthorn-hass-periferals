from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hpadvisor.config import LearnConfig
from hpadvisor.learn import Learner, Sample, delivered_kw

T0 = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def sample(  # noqa: PLR0913
    i: int,
    stored: float,
    *,
    flow: float = 0.1,
    supply: float = 45.0,
    ret: float = 45.0,
    hz: float = 0,
    outdoor: float = 0.5,
) -> Sample:
    return Sample(T0 + i * MINUTE, stored, outdoor, flow, supply, ret, hz)


def test_delivered_heat() -> None:
    # The 2026-12-29 reading: 14.45 l/min, 48.75 -> 43.75 °C, HeishaMon said 5.0 kW.
    assert delivered_kw(sample(0, 0, flow=14.45, supply=48.75, ret=43.75)) == pytest.approx(
        5.04, abs=0.01
    )
    assert delivered_kw(sample(0, 0, flow=0.13)) == 0  # pump off
    assert delivered_kw(Sample(T0, 0, 0, None, 40, 30, 0)) is None


def test_learns_the_heat_pump_output() -> None:
    learner = Learner(LearnConfig(), balance_temp=17)
    # 15.5 l/min x 8.3 K = 9.0 kW for 90 minutes
    for i in range(91):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=50))
    assert learner.est.hp_heat_kw == pytest.approx(9.0, abs=0.05)
    assert learner.est.hp_hours == pytest.approx(1.5)
    assert learner.hp_heat_kw(fallback=6) == pytest.approx(9.0, abs=0.05)
    assert Learner(LearnConfig(), 17).hp_heat_kw(fallback=6) == 6  # nothing learned yet


def test_learns_the_load_while_off() -> None:
    learner = Learner(LearnConfig(min_load_hours=2), balance_temp=17)
    # The tank loses 4.4 kWh per hour at 0.5 °C, heat pump off.
    for i in range(122):  # the first sample only primes it: windows start a minute in
        learner.observe(sample(i, 20 - 4.4 * i / 60))
    assert learner.est.load_hours == pytest.approx(2)
    assert learner.est.load_kw_per_k == pytest.approx(4.4 / 16.5, rel=0.01)
    assert learner.load_kw_per_k(fallback=0.5) == pytest.approx(0.2667, rel=0.01)


def test_learns_the_load_while_running() -> None:
    learner = Learner(LearnConfig(min_load_hours=1), balance_temp=17)
    # 9 kW in, the tank gains 4.4 kWh per hour: the house took 4.6 kW.
    for i in range(62):
        learner.observe(sample(i, 10 + 4.4 * i / 60, flow=15.5, supply=50, ret=41.7, hz=50))
    assert learner.est.load_kw_per_k == pytest.approx(4.6 / 16.5, rel=0.02)


def test_gaps_and_mild_weather_teach_nothing() -> None:
    learner = Learner(LearnConfig(), balance_temp=17)
    for i in range(50):
        learner.observe(sample(i, 20 - 4.4 * i / 60))
    for i in range(60, 120):  # a 10-minute gap restarts the window
        learner.observe(sample(i, 20 - 4.4 * i / 60))
    assert learner.est.load_hours == 0
    for i in range(130, 200):  # 15 °C: too close to balance_temp to tell
        learner.observe(sample(i, 20 - 0.5 * i / 60, outdoor=15))
    assert learner.est.load_hours == 0


def test_saved_and_loaded(tmp_path: Path) -> None:
    path = tmp_path / "hpadvisor" / "learned.json"
    learner = Learner(LearnConfig(), 17, path)
    for i in range(20):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=50))
    assert path.exists()
    again = Learner(LearnConfig(), 17, path)
    assert again.est.hp_heat_kw == pytest.approx(9.0, abs=0.05)
    path.write_text("garbage")
    assert Learner(LearnConfig(), 17, path).est.hp_heat_kw is None


def test_disabled_uses_the_config() -> None:
    learner = Learner(LearnConfig(enabled=False), 17)
    for i in range(91):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=50))
    assert learner.hp_heat_kw(fallback=6) == 6


def test_the_first_sample_weighs_no_more_than_the_others() -> None:
    learner = Learner(LearnConfig(), 17)
    learner.observe(sample(0, 20, flow=14, supply=36, ret=35.6, hz=20))  # compressor starting
    for i in range(1, 122):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=65))
    assert learner.est.hp_heat_kw == pytest.approx(9.0, abs=0.1)


def test_a_defrost_counts_against_the_output() -> None:
    learner = Learner(LearnConfig(), 17)
    for i in range(61):
        if 30 <= i < 33:  # 8 kW back out of the tank, compressor running
            s = sample(i, 20, flow=38, supply=33, ret=36, hz=40)
        elif 33 <= i < 36:  # and stopped
            s = sample(i, 20, flow=38, supply=33, ret=36, hz=0)
        else:
            s = sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=65)
        learner.observe(s)
    assert learner.est.hp_hours == pytest.approx(1.0)
    assert learner.est.hp_heat_kw == pytest.approx((54 * 9.0 - 6 * 7.95) / 60, abs=0.05)


def test_the_pump_idling_after_a_run_is_not_output() -> None:
    learner = Learner(LearnConfig(), 17)
    for i in range(61):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=65))
    for i in range(61, 100):
        learner.observe(sample(i, 20, flow=13, supply=50, ret=50.2, hz=0))
    for i in range(100, 161):
        learner.observe(sample(i, 20, flow=15.5, supply=50, ret=41.7, hz=65))
    assert learner.est.hp_heat_kw == pytest.approx(9.0, abs=0.05)


def test_negative_load_windows_count() -> None:
    learner = Learner(LearnConfig(min_load_hours=2), 17)
    # The front passes a sensor: 1 kWh "gained" in the first hour, 7.6 lost in the second.
    for i in range(122):
        stored = 20 + (i - 1) / 60 if i <= 61 else 21 - 7.6 * (i - 61) / 60
        learner.observe(sample(i, stored))
    assert learner.est.load_hours == pytest.approx(2)
    assert learner.est.load_kw_per_k == pytest.approx(3.3 / 16.5, rel=0.01)


def test_values_from_an_older_version_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "learned.json"
    path.write_text(
        '{"hp_heat_kw": 2.89, "hp_hours": 3.5, "load_kw_per_k": 0.295, "load_hours": 14.0}'
    )
    assert Learner(LearnConfig(), 17, path).est.hp_heat_kw is None
