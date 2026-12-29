"""Turn a few unreliable station readings into one outdoor temperature.

Private stations sit in sun, near walls, or freeze. With three or more usable
readings, the two that agree best are averaged, so one bad station is outvoted.
Two readings are averaged only if they agree within ``max_spread``; when they
don't, there is no way to tell which one is wrong, so there is no value. A
single reading is used as it is, marked ``single``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations

from outdoor.tnu import StationReading


@dataclass(frozen=True, slots=True)
class Combined:
    temp: float | None
    method: str
    """``pair`` (best two of three or more), ``two``, ``single``, ``disagree`` or ``none``."""
    used: tuple[str, ...]
    """Ids of the stations the value comes from."""


def usable(
    readings: list[StationReading], now: datetime, max_age: timedelta
) -> list[StationReading]:
    """Readings with a value that isn't older than ``max_age``."""
    return [
        r
        for r in readings
        if r.temp is not None and (r.updated is None or now - r.updated <= max_age)
    ]


def combine(readings: list[StationReading], max_spread: float) -> Combined:
    """Combine already `usable` readings, see the module docs."""
    temps = [(r.id, r.temp) for r in readings if r.temp is not None]
    if len(temps) >= 3:  # noqa: PLR2004
        # The closest pair; ties go to the pair that comes first in station order.
        (a, ta), (b, tb) = min(combinations(temps, 2), key=lambda p: abs(p[0][1] - p[1][1]))
        return Combined((ta + tb) / 2, "pair", (a, b))
    if len(temps) == 2:  # noqa: PLR2004
        (a, ta), (b, tb) = temps
        if abs(ta - tb) <= max_spread:
            return Combined((ta + tb) / 2, "two", (a, b))
        return Combined(None, "disagree", ())
    if temps:
        (a, ta) = temps[0]
        return Combined(ta, "single", (a,))
    return Combined(None, "none", ())


class RunningMean:
    """Mean of the values added during the last ``window``."""

    def __init__(self, window: timedelta) -> None:
        self.window = window
        self._values: deque[tuple[datetime, float]] = deque()

    def add(self, at: datetime, value: float) -> None:
        self._values.append((at, value))

    def mean(self, now: datetime) -> float | None:
        while self._values and now - self._values[0][0] > self.window:
            self._values.popleft()
        if not self._values:
            return None
        return sum(v for _, v in self._values) / len(self._values)
