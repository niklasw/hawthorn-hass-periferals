"""Electricity prices as published by the spotprice service on MQTT.

Each slot's price is what a kWh costs then: ``total`` (spot + grid transfer +
energy tax + fee, incl. VAT) when spotprice has a tariff configured, else the
plain spot ``price``. Planning on the total moves runs out of peak-tariff hours.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Slot:
    start: datetime
    end: datetime
    price: float  # öre/kWh: total incl. transfer, tax and VAT, or spot if no total


def parse_schedule(payload: bytes | str) -> list[Slot]:
    """Parse the ``spotprice/<area>/schedule`` JSON. Raises ValueError if malformed."""
    try:
        data = json.loads(payload)
        slots = [
            Slot(
                datetime.fromisoformat(p["start"]),
                datetime.fromisoformat(p["end"]),
                float(p["total"] if p.get("total") is not None else p["price"]),
            )
            for p in data["prices"]
        ]
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as e:
        raise ValueError(f"malformed price schedule: {e!r}") from e
    return sorted(slots, key=lambda s: s.start)


def average_price(slots: Sequence[Slot], start: datetime, end: datetime) -> float | None:
    """Time-weighted average price over [start, end), or None if not fully covered."""
    covered = 0.0
    weighted = 0.0
    for s in slots:
        overlap = (min(end, s.end) - max(start, s.start)).total_seconds()
        if overlap > 0:
            covered += overlap
            weighted += overlap * s.price
    total = (end - start).total_seconds()
    if total <= 0 or covered < total - 1:
        return None
    return weighted / covered
