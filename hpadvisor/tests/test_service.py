import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hpadvisor.config import Config
from hpadvisor.prices import parse_schedule
from hpadvisor.service import Service, best_outdoor

TOP = "sensors/T/esp32/2/28:37:94:8C:54:22:08:62"  # default t161 layer


def w1(temp: float | str) -> str:
    return json.dumps({"index": 4, "address": "28:37:94:8C:54:22:08:62", "value": temp})


QUARTER = timedelta(minutes=15)


def schedule(start: datetime, prices: list[float]) -> str:
    return json.dumps(
        {
            "prices": [
                {
                    "start": (start + i * QUARTER).isoformat(),
                    "end": (start + (i + 1) * QUARTER).isoformat(),
                    "price": p,
                }
                for i, p in enumerate(prices)
            ]
        }
    )


@pytest.fixture
def service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Service, list[tuple[str, str]]]:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))  # learned values go here
    svc = Service(Config(dry_run=False))
    published: list[tuple[str, str]] = []

    def publish(topic: str, payload: str, **_: Any) -> None:
        published.append((topic, payload))

    monkeypatch.setattr(svc.client, "publish", publish)
    return svc, published


LAYERS = {
    "t030": "sensors/T/esp32/2/28:FF:64:1F:5B:C6:70:B8",
    "t095": "sensors/T/esp32/2/28:FF:64:1F:5B:C5:18:4A",
    "t130": "sensors/T/esp32/2/28:F6:A0:92:54:22:09:22",
    "t161": TOP,
}


def feed_tank(svc: Service, t030: float, t095: float, t130: float, t161: float) -> None:
    for name, temp in zip(LAYERS, (t030, t095, t130, t161), strict=True):
        svc._handle(LAYERS[name], w1(temp), retained=False)


def commands(published: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(t.split("/")[-1], p) for t, p in published if "/commands/" in t]


def test_tick_runs_when_cheap_and_needed(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, published = service
    now = datetime.now(UTC)
    start = now.replace(minute=0, second=0, microsecond=0)
    svc._handle("spotprice/SE3/schedule", schedule(start, [20.0] * 8 + [300.0] * 96), retained=True)
    svc._handle("outdoor/temperature_1h", "0.5", retained=True)
    for name, value in [
        ("Heatpump_State", "0"),
        ("Z1_Heat_Request_Temp", "58"),
        ("Heating_Mode", "1"),
    ]:
        svc._handle(f"panasonic_heat_pump/main/{name}", value, retained=True)
    feed_tank(svc, 36, 38, 51, 52)

    decision = svc.tick(start)

    assert decision.on
    assert decision.reason == "planned run"
    assert commands(published) == [("SetHeatpump", "1")]
    state = json.loads(dict(published)["hpadvisor/charge/state"])
    assert state["on"]
    assert state["outdoor"] == 0.5
    assert state["load_kw"] == pytest.approx(3.135, abs=0.01)
    # All the cheap hours; it may add a dear quarter to fill the tank and save a start.
    assert datetime.fromisoformat(state["runs"][0]["end"]) >= start + timedelta(hours=2)
    assert state["runs"][0]["avg_price"] < 100


def test_dry_run_reports_what_it_would_do(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    svc = Service(Config(dry_run=True))
    published: list[tuple[str, str]] = []
    monkeypatch.setattr(svc.client, "publish", lambda t, p, **_: published.append((t, p)))
    now = datetime.now(UTC)
    start = now.replace(minute=0, second=0, microsecond=0)
    svc._handle("spotprice/SE3/schedule", schedule(start, [20.0] * 8 + [300.0] * 96), retained=True)
    svc._handle("outdoor/temperature_1h", "0.5", retained=True)
    svc._handle("panasonic_heat_pump/main/Heatpump_State", "0", retained=True)
    feed_tank(svc, 35, 36, 38, 52)  # below the need
    for minutes in range(0, 14, 2):
        assert svc.tick(now + timedelta(minutes=minutes)).on
    assert commands(published) == []
    state = json.loads(dict(published)["hpadvisor/charge/state"])
    assert state["on"]
    assert state["heatpump_on"] is False
    assert state["reason"] == "tank below need"


def test_missing_sensors_leave_it_on(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, published = service
    svc._handle("panasonic_heat_pump/main/Heatpump_State", "1", retained=True)
    svc._handle(TOP, w1(35), retained=False)  # only one layer
    decision = svc.tick(datetime.now(UTC))
    assert decision.on
    assert "missing" in decision.reason
    assert ("SetHeatpump", "0") not in commands(published)


def test_outdoor_falls_back_to_the_heat_pump(
    service: tuple[Service, list[tuple[str, str]]],
) -> None:
    svc, _ = service
    svc._handle("outdoor/temperature_1h", "1.5", retained=True)
    svc._handle("panasonic_heat_pump/main/Outside_Temp", "-1", retained=True)
    now = datetime.now(UTC)
    assert best_outdoor(svc.inputs, now) == 1.5
    assert best_outdoor(svc.inputs, now + timedelta(hours=1)) == -1
    svc._handle("outdoor/temperature_1h", "", retained=True)  # cleared: unknown
    assert best_outdoor(svc.inputs, now) == -1


def test_boost_topic_ignores_retained(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, _ = service
    svc._handle("hpadvisor/charge/boost", "1", retained=True)
    assert not svc.controller.boost_requested
    svc._handle("hpadvisor/charge/boost", "1", retained=False)
    assert svc.controller.boost_requested


def test_bad_payloads_are_rejected(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, _ = service
    with pytest.raises(ValueError):
        svc._handle(TOP, w1("n/a"), retained=False)
    with pytest.raises(ValueError):
        svc._handle("spotprice/SE3/schedule", "{}", retained=True)
    with pytest.raises(ValueError):
        svc._handle("outdoor/temperature_1h", "warm", retained=True)


def test_shutdown_switches_the_heat_pump_on(
    service: tuple[Service, list[tuple[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, published = service

    class Info:
        def wait_for_publish(self, timeout: float) -> None:
            pass

    def publish(topic: str, payload: str, **_: Any) -> Info:
        published.append((topic, payload))
        return Info()

    monkeypatch.setattr(svc.client, "publish", publish)
    for name, value in [
        ("Heatpump_State", "1"),
        ("Z1_Heat_Request_Temp", "58"),
        ("Heating_Mode", "1"),
    ]:
        svc._handle(f"panasonic_heat_pump/main/{name}", value, retained=True)
    svc._handle("outdoor/temperature_1h", "10", retained=True)
    feed_tank(svc, 55, 55, 55, 55)  # full, mild: off
    assert not svc.tick(datetime.now(UTC)).on
    published.clear()

    svc.shutdown()

    assert published == [
        ("panasonic_heat_pump/commands/SetHeatpump", "1"),
        ("hpadvisor/status", "offline"),
    ]


def test_parse_schedule_prefers_total_price() -> None:
    payload = json.dumps(
        {
            "prices": [
                {
                    "start": "2027-01-04T05:45:00+01:00",
                    "end": "2027-01-04T06:00:00+01:00",
                    "price": 50.0,
                    "total": 156.25,
                },
                {
                    "start": "2027-01-04T06:00:00+01:00",
                    "end": "2027-01-04T06:15:00+01:00",
                    "price": 40.0,
                },
            ]
        }
    )
    assert [s.price for s in parse_schedule(payload)] == [156.25, 40.0]


def test_tank_state_and_dropouts(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, published = service
    svc._handle(TOP, w1(52.0), retained=False)
    with pytest.raises(ValueError):  # dropout: the last good reading stays
        svc._handle(TOP, w1(-127), retained=False)
    svc.tick(datetime.now(UTC))
    tank = json.loads(next(p for t, p in published if t == "hpadvisor/tank/state"))
    assert tank["layers"][-1] == {"name": "t161", "height_cm": 161.0, "temp": 52.0}
    assert tank["layers"][0]["temp"] is None
    assert tank["energy_kwh"] is None
