from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from spotprice import (
    DayPrices,
    Elprisetjustnu,
    Nordpool,
    PriceCache,
    PricePoint,
    PriceSource,
    SourceError,
    SpotPriceClient,
)

DAY = date(2026, 10, 17)
START = datetime(2026, 10, 16, 22, 0, tzinfo=UTC)


def test_parse_elprisetjustnu() -> None:
    data = [
        {
            "SEK_per_kWh": 0.6131,
            "EUR_per_kWh": 0.05504,
            "EXR": 11.139148,
            "time_start": "2026-10-17T00:00:00+02:00",
            "time_end": "2026-10-17T00:15:00+02:00",
        }
    ]
    [p] = Elprisetjustnu.parse(data, "SE3")
    assert p.start == START
    assert p.end - p.start == timedelta(minutes=15)
    assert p.ore_per_kwh == pytest.approx(61.31)


def test_parse_nordpool() -> None:
    data = {
        "multiAreaEntries": [
            {
                "deliveryStart": "2026-10-16T22:00:00Z",
                "deliveryEnd": "2026-10-16T22:15:00Z",
                "entryPerArea": {"SE3": 613.09},
            }
        ]
    }
    [p] = Nordpool.parse(data, "SE3")
    assert p.start == START
    assert p.ore_per_kwh == pytest.approx(61.309)


class FakeSource(PriceSource):
    def __init__(self, name: str, result: list[PricePoint] | SourceError) -> None:
        self.name = name  # type: ignore[misc]
        self.result = result
        self.calls = 0

    def fetch(self, day: date, area: str) -> list[PricePoint]:
        self.calls += 1
        if isinstance(self.result, SourceError):
            raise self.result
        return self.result

    def _request(self, day: date, area: str) -> tuple[str, dict[str, str]]:
        raise NotImplementedError

    @staticmethod
    def parse(data: object, area: str) -> list[PricePoint]:
        raise NotImplementedError


POINTS = [PricePoint(START, START + timedelta(minutes=15), 61.31)]


@pytest.mark.parametrize("first", [SourceError("down"), []])
def test_falls_back_to_second_source(first: list[PricePoint] | SourceError) -> None:
    client = SpotPriceClient([FakeSource("a", first), FakeSource("b", POINTS)])
    result = client.get_day(DAY)
    assert result is not None
    assert result.source == "b"
    assert result.points == POINTS


def test_all_sources_fail() -> None:
    client = SpotPriceClient([FakeSource("a", SourceError("x")), FakeSource("b", [])])
    assert client.get_day(DAY) is None


def test_cache_roundtrip_and_hit(tmp_path: Path) -> None:
    cache = PriceCache(tmp_path)
    source = FakeSource("a", POINTS)
    client = SpotPriceClient([source], cache)

    first = client.get_day(DAY)
    second = client.get_day(DAY)

    assert source.calls == 1
    assert first == second == DayPrices(DAY, "SE3", "a", POINTS)


def test_corrupt_cache_is_ignored(tmp_path: Path) -> None:
    (tmp_path / f"SE3_{DAY}.json").write_text("not json")
    assert PriceCache(tmp_path).read(DAY, "SE3") is None
