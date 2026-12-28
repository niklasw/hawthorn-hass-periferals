import json
from datetime import UTC, date, datetime, timedelta

from spotprice import DayPrices, PricePoint, Settings, SpotPriceClient, Tariff
from spotprice.publisher import (
    Publisher,
    current_point,
    day_ranks,
    schedule_payload,
    seconds_to_next_slot,
)

DAY = date(2026, 10, 17)
START = datetime(2026, 10, 16, 22, 0, tzinfo=UTC)  # 00:00 Stockholm time
QUARTER = timedelta(minutes=15)
DAYS = [
    DayPrices(
        DAY,
        "SE3",
        "nordpool",
        [PricePoint(START + i * QUARTER, START + (i + 1) * QUARTER, 60.0 + i) for i in range(4)],
    )
]


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str, qos: int, retain: bool) -> None:
        assert qos == 1
        assert retain
        self.published.append((topic, payload))


class FakePrices(SpotPriceClient):
    def __init__(self, days: list[DayPrices]) -> None:
        super().__init__(sources=[])
        self.days = days

    def get_upcoming(self, area: str = "SE3", now: datetime | None = None) -> list[DayPrices]:
        return self.days


def test_schedule_payload_uses_local_time() -> None:
    payload = schedule_payload(DAYS, "SE3")
    assert payload["sources"] == {"2026-10-17": "nordpool"}
    assert payload["prices"][0] == {
        "start": "2026-10-17T00:00:00+02:00",
        "end": "2026-10-17T00:15:00+02:00",
        "price": 60.0,
        "rank": 0,
    }


def test_current_point() -> None:
    point = current_point(DAYS, START + timedelta(minutes=20))
    assert point is not None
    assert point.ore_per_kwh == 61.0
    assert current_point(DAYS, START - timedelta(seconds=1)) is None


def test_seconds_to_next_slot() -> None:
    assert seconds_to_next_slot(START + timedelta(minutes=20)) == 600
    assert seconds_to_next_slot(START) == 900


def test_publishes_only_changes_until_forget() -> None:
    mqtt = FakeMqtt()
    publisher = Publisher(mqtt, FakePrices(DAYS), Settings())

    publisher.tick(START)
    publisher.tick(START + timedelta(minutes=1))  # nothing changed
    assert [t for t, _ in mqtt.published] == [
        "spotprice/SE3/schedule",
        "spotprice/SE3/now",
        "spotprice/SE3/now_rank",
    ]
    assert json.loads(mqtt.published[0][1])["area"] == "SE3"
    assert mqtt.published[1][1] == "60.000"
    assert mqtt.published[2][1] == "0"

    publisher.tick(START + QUARTER)  # new slot: only the current price and rank change
    assert mqtt.published[-2:] == [("spotprice/SE3/now", "61.000"), ("spotprice/SE3/now_rank", "1")]
    assert len(mqtt.published) == 5

    publisher.forget()
    publisher.tick(START + QUARTER)
    assert len(mqtt.published) == 8


def test_now_cleared_without_prices() -> None:
    mqtt = FakeMqtt()
    Publisher(mqtt, FakePrices([]), Settings()).tick(START)
    assert mqtt.published[-2:] == [("spotprice/SE3/now", ""), ("spotprice/SE3/now_rank", "")]


TARIFF = Tariff(date(2026, 1, 1), transfer_peak=80.0, transfer_low=32.0, energy_tax=36.0)


def test_schedule_payload_with_tariff() -> None:
    entry = schedule_payload(DAYS, "SE3", (TARIFF,))["prices"][0]
    # Saturday 00:00: low rate
    assert entry["price"] == 60.0
    assert (entry["transfer"], entry["tax"], entry["fee"], entry["peak"]) == (
        32.0,
        36.0,
        0.0,
        False,
    )
    assert entry["total"] == round((60 + 32 + 36) * 1.25, 3)


def test_publishes_now_total_with_tariff() -> None:
    mqtt = FakeMqtt()
    Publisher(mqtt, FakePrices(DAYS), Settings(tariffs=(TARIFF,))).tick(START)
    assert mqtt.published[-1] == ("spotprice/SE3/now_total", "160.000")


def test_rank_uses_total_price() -> None:
    # Monday 2027-01-04 05:30-06:30 Stockholm: spot drops at 06:00, but peak transfer starts.
    start = datetime(2027, 1, 4, 4, 30, tzinfo=UTC)
    spots = [50.0, 50.0, 40.0, 40.0, 60.0]
    day = DayPrices(
        date(2027, 1, 4),
        "SE3",
        "nordpool",
        [
            PricePoint(start + i * QUARTER, start + (i + 1) * QUARTER, p)
            for i, p in enumerate(spots)
        ],
    )
    by_spot = day_ranks(day)
    assert [by_spot[p.start] for p in day.points] == [2, 3, 0, 1, 4]
    by_total = day_ranks(day, (TARIFF,))  # 32 öre before 06:00, 80 after
    assert [by_total[p.start] for p in day.points] == [0, 1, 2, 3, 4]
    entries = schedule_payload([day], "SE3", (TARIFF,))["prices"]
    assert [e["rank"] for e in entries] == [0, 1, 2, 3, 4]
