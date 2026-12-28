"""Grid transfer fees, energy tax and VAT on top of the spot price.

Swedish time-of-use grid tariffs (e.g. Vattenfall's) charge a peak rate on
weekdays 06-22 in the winter months and a low rate otherwise. Tariffs change
over time, so several can be configured, each valid from a date. All amounts
are öre/kWh excluding VAT; only ``total`` includes VAT.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from spotprice.client import LOCAL_TZ

HOURS_PER_DAY = 24
MONTHS = range(1, 13)
WEEKDAYS = range(1, 8)  # ISO: Monday = 1


@dataclass(frozen=True, slots=True)
class Tariff:
    valid_from: date
    transfer_peak: float  # grid transfer fee during peak hours
    transfer_low: float  # ... and at all other times
    energy_tax: float = 36.0
    supplier_fee: float = 0.0  # retailer's mark-up per kWh
    vat: float = 0.25
    peak_months: tuple[int, ...] = (1, 2, 3, 11, 12)
    peak_weekdays: tuple[int, ...] = (1, 2, 3, 4, 5)
    peak_hours: tuple[int, int] = (6, 22)  # [start, end) local time

    def validate(self) -> None:
        start, end = self.peak_hours
        if not 0 <= start < end <= HOURS_PER_DAY:
            raise ValueError(f"tariff {self.valid_from}: need 0 <= peak_hours start < end <= 24")
        if not set(self.peak_months) <= set(MONTHS):
            raise ValueError(f"tariff {self.valid_from}: peak_months must be 1-12")
        if not set(self.peak_weekdays) <= set(WEEKDAYS):
            raise ValueError(f"tariff {self.valid_from}: peak_weekdays must be 1-7 (Monday = 1)")
        if not 0 <= self.vat < 1:
            raise ValueError(f"tariff {self.valid_from}: vat is a fraction, e.g. 0.25")

    def is_peak(self, t: datetime) -> bool:
        local = t.astimezone(LOCAL_TZ)
        start, end = self.peak_hours
        return (
            local.month in self.peak_months
            and local.isoweekday() in self.peak_weekdays
            and start <= local.hour < end
        )


@dataclass(frozen=True, slots=True)
class Cost:
    """What one kWh costs in a slot, öre/kWh."""

    spot: float
    transfer: float
    tax: float
    fee: float
    peak: bool
    total: float  # sum of the above, VAT included


def tariff_at(tariffs: Sequence[Tariff], t: datetime) -> Tariff | None:
    """The tariff in force at ``t`` (latest ``valid_from`` on or before its local date)."""
    day = t.astimezone(LOCAL_TZ).date()
    valid = [tf for tf in tariffs if tf.valid_from <= day]
    return max(valid, key=lambda tf: tf.valid_from) if valid else None


def cost(tariffs: Sequence[Tariff], start: datetime, spot: float) -> Cost | None:
    """Full cost of a slot starting at ``start``, or None if no tariff covers it."""
    tf = tariff_at(tariffs, start)
    if tf is None:
        return None
    peak = tf.is_peak(start)
    transfer = tf.transfer_peak if peak else tf.transfer_low
    total = (spot + transfer + tf.energy_tax + tf.supplier_fee) * (1 + tf.vat)
    return Cost(spot, transfer, tf.energy_tax, tf.supplier_fee, peak, total)
