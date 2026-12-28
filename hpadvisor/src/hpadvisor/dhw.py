"""Hot water (DHW) tank scheduling.

The tank cools at roughly ``cooling_rate`` °C/h (losses plus typical use). Each
time it is allowed to reheat, the planner picks the start time with the lowest
average price over the heating run (total price incl. grid transfer when
spotprice provides it, see `hpadvisor.prices`), among the times between:

* **earliest**: when the tank has cooled ``min_reheat`` below ``boost_temp``
  (no short top-ups), and
* **deadline**: when the tank is predicted to reach ``min_temp``.

A run heats to ``boost_temp`` and ends when it is reached, or after
``max_run_hours`` as a safety stop.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from hpadvisor.config import DhwConfig
from hpadvisor.prices import Slot, average_price

MIN_RUN = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Plan:
    start: datetime
    end: datetime
    deadline: datetime
    avg_price: float | None  # öre/kWh over the run, None if prices are missing
    reason: str


def _hours(h: float) -> timedelta:
    return timedelta(hours=h)


def plan_run(now: datetime, tank_temp: float, slots: Sequence[Slot], cfg: DhwConfig) -> Plan:
    """When to start the next heating run."""
    deadline = now + _hours(max(tank_temp - cfg.min_temp, 0) / cfg.cooling_rate)
    allowed_below = cfg.boost_temp - cfg.min_reheat
    earliest = min(now + _hours(max(tank_temp - allowed_below, 0) / cfg.cooling_rate), deadline)

    def run_length(start: datetime) -> timedelta:
        temp_at_start = tank_temp - cfg.cooling_rate * (start - now) / _hours(1)
        rise = max(cfg.boost_temp - temp_at_start, 0)
        return max(_hours(rise / cfg.heating_rate), MIN_RUN)

    candidates = [earliest] + [s.start for s in slots if earliest < s.start <= deadline]
    priced = [
        (price, start, start + run_length(start))
        for start in candidates
        if (price := average_price(slots, start, start + run_length(start))) is not None
    ]
    if priced:
        price, start, end = min(priced, key=lambda c: (round(c[0], 6), c[1]))
        reason = "cheapest window before deadline"
        if tank_temp <= cfg.min_temp:
            reason = "tank below minimum"
        return Plan(start, end, deadline, price, reason)
    # No usable prices: behave like a thermostat and heat at the deadline.
    return Plan(
        deadline, deadline + run_length(deadline), deadline, None, "no prices, heat at deadline"
    )


@dataclass(frozen=True, slots=True)
class Decision:
    heating: bool
    reason: str
    plan: Plan | None = None


class DhwController:
    """Decides, tick by tick, whether a heating run should be active."""

    def __init__(self, cfg: DhwConfig) -> None:
        self.cfg = cfg
        self.run_started: datetime | None = None
        self.boost_requested = False

    @property
    def heating(self) -> bool:
        return self.run_started is not None

    def request_boost(self) -> None:
        """Start a run on the next tick regardless of price (e.g. guests coming)."""
        self.boost_requested = True

    def step(self, now: datetime, tank_temp: float | None, slots: Sequence[Slot]) -> Decision:
        if tank_temp is None:
            # Fail safe: leave the tank to the heat pump's own thermostat.
            self.run_started = None
            return Decision(heating=False, reason="no recent tank temperature")

        if self.run_started is not None:
            return self._continue_run(now, self.run_started, tank_temp)

        if self.boost_requested:
            self.boost_requested = False
            self.run_started = now
            return Decision(heating=True, reason="manual boost")

        plan = plan_run(now, tank_temp, slots, self.cfg)
        if plan.start <= now:
            self.run_started = now
            return Decision(heating=True, reason=plan.reason, plan=plan)
        return Decision(heating=False, reason="waiting for planned start", plan=plan)

    def _continue_run(self, now: datetime, started: datetime, tank_temp: float) -> Decision:
        if tank_temp >= self.cfg.boost_temp - self.cfg.done_margin:
            reason = "boost temperature reached"
        elif now - started >= _hours(self.cfg.max_run_hours):
            reason = "max run time reached"
        else:
            return Decision(heating=True, reason="heating run in progress")
        self.run_started = None
        return Decision(heating=False, reason=reason)
