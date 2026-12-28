import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hpadvisor.config import Config
from hpadvisor.prices import parse_schedule
from hpadvisor.service import Service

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
def service(monkeypatch: pytest.MonkeyPatch) -> tuple[Service, list[tuple[str, str]]]:
    svc = Service(Config(dry_run=False))
    published: list[tuple[str, str]] = []

    def publish(topic: str, payload: str, **_: Any) -> None:
        published.append((topic, payload))

    monkeypatch.setattr(svc.client, "publish", publish)
    return svc, published


def test_tick_starts_run_in_cheap_slot(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, published = service
    now = datetime.now(UTC)
    start = now.replace(minute=0, second=0, microsecond=0)
    svc._handle("spotprice/SE3/schedule", schedule(start, [20] * 48), retained=True)
    svc._handle(TOP, w1(43), retained=False)
    svc._handle("panasonic_heat_pump/main/DHW_Heat_Delta", "-5", retained=True)

    decision = svc.tick(now)

    assert decision.heating
    commands = [(t, p) for t, p in published if "/commands/" in t]
    assert commands == [
        ("panasonic_heat_pump/commands/SetDHWTemp", "50"),
        ("panasonic_heat_pump/commands/SetForceDHW", "1"),
    ]
    state = json.loads(dict(published)["hpadvisor/dhw/state"])
    assert state["heating"]
    assert state["tank_temp"] == 43


def test_stale_tank_temperature_is_ignored(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, published = service
    svc._handle(TOP, w1(35), retained=False)
    decision = svc.tick(datetime.now(UTC) + timedelta(hours=1))
    assert not decision.heating
    assert decision.reason == "no recent tank temperature"
    assert (
        "panasonic_heat_pump/commands/SetDHWTemp",
        "45",
    ) in published  # idle: HP's own thermostat


def test_boost_topic_ignores_retained(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, _ = service
    svc._handle("hpadvisor/dhw/boost", "1", retained=True)
    assert not svc.controller.boost_requested
    svc._handle("hpadvisor/dhw/boost", "1", retained=False)
    assert svc.controller.boost_requested


def test_bad_payloads_are_rejected(service: tuple[Service, list[tuple[str, str]]]) -> None:
    svc, _ = service
    with pytest.raises(ValueError):
        svc._handle(TOP, w1("n/a"), retained=False)
    with pytest.raises(ValueError):
        svc._handle("spotprice/SE3/schedule", "{}", retained=True)


def test_shutdown_mid_run_restores_idle(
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
    svc._handle(TOP, w1(39), retained=False)
    assert svc.tick(datetime.now(UTC)).heating
    published.clear()

    svc.shutdown()

    assert published == [
        ("panasonic_heat_pump/commands/SetDHWTemp", "45"),
        ("panasonic_heat_pump/commands/SetForceDHW", "0"),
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
    decision = svc.tick(datetime.now(UTC))
    assert decision.reason != "no recent tank temperature"
    tank = json.loads(next(p for t, p in published if t == "hpadvisor/tank/state"))
    assert tank["layers"][-1] == {"name": "t161", "height_cm": 161.0, "temp": 52.0}
    assert tank["layers"][0]["temp"] is None
    assert tank["energy_kwh"] is None
