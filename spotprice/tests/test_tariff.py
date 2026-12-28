from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from spotprice import Settings, Tariff, cost
from spotprice.tariff import tariff_at

T2026 = Tariff(date(2026, 1, 1), transfer_peak=53.6, transfer_low=21.44, supplier_fee=7.0)
T2027 = Tariff(date(2027, 1, 1), transfer_peak=80.0, transfer_low=32.0, supplier_fee=7.0)
TARIFFS = (T2027, T2026)  # order does not matter


def utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("t", "peak"),
    [
        (utc(2027, 1, 4, 5, 0), True),  # Monday 06:00 Stockholm
        (utc(2027, 1, 4, 4, 45), False),  # Monday 05:45
        (utc(2027, 1, 4, 20, 45), True),  # Monday 21:45
        (utc(2027, 1, 4, 21, 0), False),  # Monday 22:00
        (utc(2027, 1, 2, 12, 0), False),  # Saturday
        (utc(2027, 4, 5, 10, 0), False),  # Monday in April
        (utc(2027, 11, 1, 10, 0), True),  # Monday in November
    ],
)
def test_is_peak(t: datetime, peak: bool) -> None:
    assert T2027.is_peak(t) is peak


def test_tariff_switches_at_local_midnight() -> None:
    assert tariff_at(TARIFFS, utc(2026, 12, 31, 22, 59)) is T2026  # 23:59 Stockholm
    assert tariff_at(TARIFFS, utc(2026, 12, 31, 23, 0)) is T2027  # 00:00 Stockholm
    assert tariff_at(TARIFFS, utc(2025, 6, 1, 12, 0)) is None


def test_cost_adds_fees_and_vat() -> None:
    c = cost(TARIFFS, utc(2027, 1, 4, 9, 0), spot=50.0)
    assert c is not None
    assert c.peak
    assert c.transfer == 80.0
    assert c.total == pytest.approx((50 + 80 + 36 + 7) * 1.25)
    low = cost(TARIFFS, utc(2027, 1, 4, 23, 0), spot=50.0)
    assert low is not None
    assert low.total == pytest.approx((50 + 32 + 36 + 7) * 1.25)
    assert cost((), utc(2027, 1, 4, 9, 0), spot=50.0) is None


def test_load_settings(tmp_path: Path) -> None:
    path = tmp_path / "spotprice.toml"
    path.write_text(
        """
area = "SE4"
[mqtt]
host = "broker.lan"
password = "from-file"
[[tariff]]
valid_from = 2027-01-01
transfer_peak = 80
transfer_low = 32
peak_hours = [7, 20]
"""
    )
    s = Settings.load(path, env={"MQTT_PASSWORD": "secret", "MQTT_PORT": "1884"})
    assert s.area == "SE4"
    assert s.prefix == "spotprice/SE4"
    assert (s.mqtt.host, s.mqtt.port, s.mqtt.password) == ("broker.lan", 1884, "secret")
    assert s.tariffs[0].peak_hours == (7, 20)
    assert s.tariffs[0].energy_tax == 36.0


def test_load_example_config() -> None:
    example = Path(__file__).parents[1] / "spotprice.example.toml"
    s = Settings.load(example, env={})
    assert [t.valid_from.year for t in s.tariffs] == [2026, 2027]


def test_defaults_without_file() -> None:
    s = Settings.load(env={"SPOTPRICE_AREA": "SE2"})
    assert (s.area, s.prefix, s.mqtt.host, s.tariffs) == ("SE2", "spotprice/SE2", "localhost", ())


@pytest.mark.parametrize(
    "toml",
    [
        "aera = 'SE3'",
        "[mqtt]\nhots = 'x'",
        "[[tariff]]\nvalid_from = 2027-01-01\ntransfer_peak = 80",
        "[[tariff]]\nvalid_from = '2027-01-01'\ntransfer_peak = 80\ntransfer_low = 32",
        "[[tariff]]\nvalid_from = 2027-01-01\ntransfer_peak = 80\ntransfer_low = 32\n"
        "peak_hours = [22, 6]",
        "[[tariff]]\nvalid_from = 2027-01-01\ntransfer_peak = 80\ntransfer_low = 32\n"
        "[[tariff]]\nvalid_from = 2027-01-01\ntransfer_peak = 80\ntransfer_low = 32",
    ],
)
def test_bad_config(tmp_path: Path, toml: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(toml)
    with pytest.raises(ValueError):
        Settings.load(path, env={})
