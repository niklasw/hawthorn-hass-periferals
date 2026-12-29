import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests

from outdoor.combine import RunningMean, combine, usable
from outdoor.config import Settings
from outdoor.service import Outdoor, startup_wait
from outdoor.tnu import LOCAL_TZ, ApiError, StationReading, parse_response

NOW = datetime(2026, 12, 29, 9, 10, tzinfo=LOCAL_TZ)
FRESH = NOW - timedelta(minutes=4)

# A verbose answer, trimmed to the fields we read.
RESPONSE = {
    "title": "Temperatur.nu API 1.20",
    "client": "unsigned",
    "stations": [
        {
            "title": "Huddinge/Ormkärr",
            "id": "ormkarr",
            "temp": "0.5",
            "lastUpdate": "2026-12-29 09:06:12",
            "felmeddelande": "Ok",
        },
        {
            "title": "Huddinge/Vistaberg",
            "id": "vistaberg",
            "temp": "N/A",
            "lastUpdate": "2026-12-29 08:01:00",
            "felmeddelande": "Station offline",
        },
        {"title": "Stockholm/Hökarängen", "id": "hokarangen", "temp": "1.2"},
    ],
}


def r(id_: str, temp: float | None, updated: datetime | None = FRESH) -> StationReading:
    return StationReading(id_, id_, temp, updated)


# --- tnu ---------------------------------------------------------------------


def test_parse_response() -> None:
    a, b, c = parse_response(RESPONSE)
    assert a == StationReading(
        "ormkarr", "Huddinge/Ormkärr", 0.5, datetime(2026, 12, 29, 9, 6, 12, tzinfo=LOCAL_TZ)
    )
    assert b.temp is None
    assert b.message == "Station offline"
    assert c.temp == 1.2
    assert c.updated is None


def test_parse_decimal_comma_and_nonsense() -> None:
    data = {"stations": [{"id": "a", "temp": "-3,5"}, {"id": "b", "temp": "99"}, {"x": 1}]}
    a, b = parse_response(data)
    assert a.temp == -3.5
    assert b.temp is None


@pytest.mark.parametrize(
    ("data", "blocked"),
    [
        ({"client": "blocked", "error": "Too many unsigned requests"}, True),
        ({"error": "This client has been blocked"}, True),
        ({"error": "Client access forbidden or no client provided"}, False),
        ([], False),
        ({"title": "x"}, False),
    ],
)
def test_parse_errors(data: object, blocked: bool) -> None:
    with pytest.raises(ApiError) as e:
        parse_response(data)
    assert e.value.blocked is blocked


# --- combine -----------------------------------------------------------------


def test_best_pair_outvotes_the_odd_one() -> None:
    c = combine([r("a", 0.5), r("b", 4.0), r("c", 1.2)], max_spread=3.0)
    assert c.method == "pair"
    assert c.used == ("a", "c")
    assert c.temp == pytest.approx(0.85)


def test_two_agree_or_not() -> None:
    c = combine([r("a", 1.0), r("b", 2.0)], max_spread=3.0)
    assert (c.temp, c.method, c.used) == (1.5, "two", ("a", "b"))
    c = combine([r("a", 1.0), r("b", 5.0)], max_spread=3.0)
    assert (c.temp, c.method) == (None, "disagree")


def test_single_and_none() -> None:
    assert combine([r("a", -2.0)], 3.0).method == "single"
    assert combine([r("a", -2.0)], 3.0).temp == -2.0
    assert combine([], 3.0).method == "none"


def test_usable_drops_missing_and_old() -> None:
    old = NOW - timedelta(minutes=45)
    readings = [r("a", 1.0), r("b", None), r("c", 2.0, old), r("d", 3.0, None)]
    assert [x.id for x in usable(readings, NOW, timedelta(minutes=30))] == ["a", "d"]


def test_running_mean() -> None:
    m = RunningMean(timedelta(hours=1))
    assert m.mean(NOW) is None
    m.add(NOW, 0.0)
    m.add(NOW + timedelta(minutes=30), 2.0)
    assert m.mean(NOW + timedelta(minutes=30)) == 1.0
    assert m.mean(NOW + timedelta(minutes=61)) == 2.0


# --- config ------------------------------------------------------------------


def test_defaults() -> None:
    s = Settings.load(env={})
    assert s.stations == ("ormkarr", "hokarangen", "vistaberg")
    assert s.prefix == "outdoor"


def test_load_file_and_env(tmp_path: Path) -> None:
    f = tmp_path / "outdoor.toml"
    f.write_text('stations = ["a", "b"]\ncli = "from-file"\ninterval_minutes = 15\n')
    s = Settings.load(f, env={"OUTDOOR_CLI": "me@example.org", "MQTT_HOST": "broker"})
    assert s.stations == ("a", "b")
    assert s.cli == "me@example.org"
    assert s.interval_minutes == 15.0
    assert s.mqtt.host == "broker"


@pytest.mark.parametrize(
    "text",
    [
        "interval_minutes = 2",
        "stations = []",
        'stations = ["a", "a"]',
        'stations = "a"',
        "colour = 1",
        "max_spread = 0",
    ],
)
def test_bad_config(tmp_path: Path, text: str) -> None:
    f = tmp_path / "outdoor.toml"
    f.write_text(text)
    with pytest.raises(ValueError):
        Settings.load(f, env={})


# --- service -----------------------------------------------------------------


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str, qos: int, retain: bool) -> None:
        assert qos == 1
        assert retain
        self.published.append((topic, payload))

    def last(self, topic: str) -> str:
        return next(p for t, p in reversed(self.published) if t == topic)


class FakeFetcher:
    def __init__(self) -> None:
        self.result: list[StationReading] | Exception = []
        self.calls = 0

    def __call__(self) -> list[StationReading]:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def service() -> tuple[Outdoor, FakeMqtt, FakeFetcher]:
    mqtt, fetcher = FakeMqtt(), FakeFetcher()
    return Outdoor(mqtt, Settings(), fetcher), mqtt, fetcher


def test_tick_publishes() -> None:
    svc, mqtt, fetcher = service()
    fetcher.result = [r("ormkarr", 0.5), r("vistaberg", 1.6), r("hokarangen", 1.2)]
    assert svc.tick(NOW) == timedelta(minutes=10)
    assert mqtt.last("outdoor/temperature") == "1.4"
    assert mqtt.last("outdoor/temperature_1h") == "1.4"
    state = json.loads(mqtt.last("outdoor/state"))
    assert state["method"] == "pair"
    assert state["used"] == ["vistaberg", "hokarangen"]
    assert [s["used"] for s in state["stations"]] == [False, True, True]

    # Unchanged values are not sent again.
    n = len(mqtt.published)
    svc.tick(NOW)
    assert len(mqtt.published) == n


def test_holds_then_clears_without_stations() -> None:
    svc, mqtt, fetcher = service()
    fetcher.result = [r("a", 1.0)]
    svc.tick(NOW)
    fetcher.result = [r("a", None)]
    svc.tick(NOW + timedelta(minutes=50))
    assert mqtt.last("outdoor/temperature") == "1.0"
    svc.tick(NOW + timedelta(minutes=70))
    assert mqtt.last("outdoor/temperature") == ""
    assert json.loads(mqtt.last("outdoor/state"))["method"] == "none"


def test_backoff_and_blocked() -> None:
    svc, mqtt, fetcher = service()
    fetcher.result = requests.ConnectionError("down")
    assert svc.tick(NOW) == timedelta(minutes=10)
    assert svc.tick(NOW) == timedelta(minutes=20)
    assert svc.tick(NOW) == timedelta(minutes=40)
    assert svc.tick(NOW) == timedelta(hours=1)
    assert mqtt.last("outdoor/temperature") == ""  # never had a value
    fetcher.result = ApiError("Too many unsigned requests")
    assert svc.tick(NOW) == timedelta(hours=1)
    fetcher.result = [r("a", 1.0)]
    assert svc.tick(NOW) == timedelta(minutes=10)
    assert svc.failures == 0


def test_republish_does_not_fetch() -> None:
    svc, mqtt, fetcher = service()
    fetcher.result = [r("a", 1.0)]
    svc.tick(NOW)
    n = len(mqtt.published)
    svc.republish()
    assert fetcher.calls == 1
    assert len(mqtt.published) == 2 * n


def test_startup_wait(tmp_path: Path) -> None:
    f = tmp_path / "last_request"
    assert startup_wait(f, NOW) == 0.0
    f.write_text((NOW - timedelta(minutes=2)).isoformat())
    assert startup_wait(f, NOW) == 180.0
    f.write_text((NOW - timedelta(minutes=7)).isoformat())
    assert startup_wait(f, NOW) == 0.0
    f.write_text((NOW + timedelta(days=1)).isoformat())  # clock jumped: wait at most 5 min
    assert startup_wait(f, NOW) == 300.0
    f.write_text("garbage")
    assert startup_wait(f, NOW) == 0.0
