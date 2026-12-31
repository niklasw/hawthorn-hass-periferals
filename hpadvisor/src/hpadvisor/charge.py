"""When to run the heat pump: charge the stratified tank in cheap hours.

The heat pump runs in fixed outlet mode and is switched as a whole (on: full
run at ``charge_target``, off: compressor *and* circulation pump stopped, so the
tank stays stratified). Between runs the tank alone feeds two consumers:

**Radiators.** The 4-way shunt draws hot water at ``radiator_draw_cm`` and the
return comes back at the bottom, so the cold water rises from below like a front
(seen on 2026-12-29: the bottom fell 13 K in an hour, the top 0.1 K). The heat
left for the radiators is the water below the draw point that is still at least
the needed supply temperature, counted down to the return temperature, top down
until the first layer that is too cold (`usable_kwh`). The house uses it at
``heat_load_kw(outdoor)``; the needed supply follows ``radiator_curve``.

**Hot water.** The upper coil sits in the top layer (``dhw_layer``), above the
draw point. It cools at ``dhw_cooling_rate`` while off and must stay at or
above ``dhw_min``.

**The front between the sensors.** With four sensors the usable heat would fall in
three big jumps. `FrontTracker` follows the front from one sensor to the next at the
speed the load gives, and corrects both position and speed at each sensor it passes.

`plan` finds the cheapest on/off schedule for the next ``horizon_hours`` in
15-minute steps: electricity at each step's price, plus ``start_cost`` for each
start, plus a prohibitive cost for letting a need down. Heat left at the end is
worth the average price, so the plan doesn't just run the tank empty. Running
costs more the fuller (hotter) the tank is. `ChargeController` replans every tick,
follows the plan's first step and keeps the minimum times against what was
actually done.

The compressor says nothing about whether the heat pump runs: it stops during every
defrost. ``Heatpump_State`` tells on from off, and the tank sensors tell full.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from typing import NamedTuple

from hpadvisor.config import ChargeConfig, FrostConfig
from hpadvisor.heishamon import HeatPumpState
from hpadvisor.prices import Slot, average_price
from hpadvisor.tank import WATER_KWH_PER_LITRE_KELVIN, TankConfig, TankSnapshot, slices

log = logging.getLogger(__name__)

STEP = timedelta(minutes=15)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
FULL_SLACK_K = 1.0  # full: the coldest layer is this close to charge_target - full_margin
PACE_LIMITS = (0.5, 1.5)
PACE_START = 0.8  # mean of seven measured stretches, 2026-12-29/31 (0.66-0.93)
PACE_WEIGHT = 0.3  # how much each measured stretch corrects the front's speed

# Planner: costs in öre (the unit of price x kWh).
SHORTFALL_COST = 1e5  # per kWh of radiator heat missing, or K x h of too cold hot water
HOLDING_COST = 0.05  # per kWh stored and hour: with equal prices, run later
UNKNOWN_PRICE = 100.0  # when no price at all is known; any constant gives the same plan
UNMET_AFTER = timedelta(hours=1)  # needs broken later than this can't be met by running now
ENERGY_BIN = 0.25  # kWh: plans this close to each other are compared on cost alone
TOP_BIN, TOP_BINS = 2.0, 4  # K, and how many above dhw_min are told apart


# --- The model ------------------------------------------------------------------


def radiator_need(cfg: ChargeConfig, outdoor: float) -> float:
    """Supply temperature the radiators need: ``radiator_curve``, linear, flat outside."""
    curve = cfg.radiator_curve
    if outdoor <= curve[0][0]:
        return curve[0][1]
    for (x0, t0), (x1, t1) in pairwise(curve):
        if outdoor <= x1:
            return t0 + (t1 - t0) * (outdoor - x0) / (x1 - x0)
    return curve[-1][1]


def heat_load_kw(cfg: ChargeConfig, outdoor: float) -> float:
    """What the house draws from the tank (radiators and floor heating)."""
    return max(0.0, cfg.load_kw_per_k * (cfg.balance_temp - outdoor))


def _hot_from_top(
    tank: TankConfig, layers: dict[str, float | None], need: float
) -> tuple[float, float | None]:
    """Heights of the highest cold sensor (0: none) and of the lowest hot one above it."""
    lowest_hot = None
    for layer in reversed(tank.layers):
        temp = layers[layer.name]
        if temp is None or temp < need:
            return layer.height_cm, lowest_hot
        lowest_hot = layer.height_cm
    return 0.0, lowest_hot


@dataclass(slots=True)
class FrontTracker:
    """Where the cold water ends while the heat pump is off, between the sensors too.

    The radiators' return pushes the front up by load / heat per cm. ``pace`` is how
    fast it really goes compared to that, measured from sensor to sensor: it takes up
    errors in the load, the tank's volume and the sensors' heights.
    """

    cm: float | None = None  # None: unknown, or the heat pump runs (it mixes the tank)
    pace: float = PACE_START
    _at: datetime | None = field(default=None, repr=False)
    _cold: float = field(default=0.0, repr=False)  # the highest cold sensor
    _since: float | None = field(default=None, repr=False)  # cm at pace 1 since it got cold

    def update(  # noqa: PLR0913 (the tank and what drains it)
        self,
        now: datetime,
        cfg: TankConfig,
        layers: dict[str, float | None],
        *,
        off: bool,
        need: float,
        return_temp: float,
        load_kw: float,
        draw_cm: float,
    ) -> None:
        dt, self._at = (now - self._at if self._at else timedelta(0)), now
        cold, hot = _hot_from_top(cfg, layers, need)
        hot_temp = next((layers[x.name] for x in cfg.layers if x.height_cm == hot), None)
        known = all(t is not None for t in layers.values())
        if not off or hot is None or hot_temp is None or hot_temp <= return_temp or not known:
            self.cm = self._since = None
            return
        if self.cm is None:  # just switched off (or just started)
            self.cm = (cold + hot) / 2 if cold else 0.0
            self._cold, self._since = cold, None
            return
        per_cm = cfg.volume_l / cfg.height_cm * WATER_KWH_PER_LITRE_KELVIN
        moved = load_kw * (dt / HOUR) / (per_cm * (hot_temp - return_temp))
        self.cm += moved * self.pace
        if self._since is not None:
            self._since += moved
        if cold > self._cold:  # it has just passed a sensor
            if self._since:
                lo, hi = PACE_LIMITS
                measured = min(hi, max(lo, (cold - self._cold) / self._since))
                self.pace += PACE_WEIGHT * (measured - self.pace)
            self.cm, self._cold, self._since = cold, cold, 0.0
        self.cm = max(cold, min(self.cm, hot, draw_cm))


def tank_full(cfg: ChargeConfig, layers: dict[str, float | None]) -> bool:
    """Every layer is about as hot as the heat pump can make it."""
    limit = cfg.charge_target - cfg.full_margin - FULL_SLACK_K
    return all(t is not None and t >= limit for t in layers.values())


def usable_kwh(  # noqa: PLR0913 (keyword-only)
    tank: TankConfig,
    layers: dict[str, float | None],
    *,
    need: float,
    return_temp: float,
    draw_cm: float,
    front_cm: float | None = None,
) -> float | None:
    """Heat the radiators can still get from the tank, None if a sensor is missing.

    ``front_cm``: where the cold water ends (`FrontTracker`). Without it the front is
    taken to be halfway between the last cold and the first hot sensor.
    """
    litre_per_cm = tank.volume_l / tank.height_cm
    lowest_hot = None
    if front_cm is not None:
        _, lowest_hot = _hot_from_top(tank, layers, need)
    total = 0.0
    for layer, (lo, hi) in reversed(list(zip(tank.layers, slices(tank), strict=True))):
        if lo >= draw_cm:
            continue  # above the draw point: hot water's, not the radiators'
        temp = layers[layer.name]
        if temp is None:
            return None
        if temp < need:
            break  # the front: everything below is colder still
        bottom = front_cm if front_cm is not None and layer.height_cm == lowest_hot else lo
        litres = max(0.0, min(hi, draw_cm) - bottom) * litre_per_cm
        total += litres * max(temp - return_temp, 0.0) * WATER_KWH_PER_LITRE_KELVIN
    return total


def return_temperature(cfg: ChargeConfig, tank: TankSnapshot) -> float:
    return tank.pipes.get("radiator_return") or cfg.radiator_return_fallback


@dataclass(frozen=True, slots=True)
class Model:
    """The tank's state and the house's needs right now."""

    outdoor: float
    load_kw: float
    need: float  # needed radiator supply incl. margin, °C
    return_temp: float
    usable_kwh: float
    full_kwh: float  # usable_kwh of a fully charged tank
    top: float  # dhw_layer temperature
    lukewarm_kwh: float = 0.0  # a mixed tank with no more than this is too cold for the radiators

    @classmethod
    def build(  # noqa: PLR0913 (what the model is made of)
        cls,
        cfg: ChargeConfig,
        tank_cfg: TankConfig,
        tank: TankSnapshot,
        outdoor: float,
        front: FrontTracker | None = None,
        *,
        running: bool = False,
    ) -> Model | None:
        """None when a tank sensor the model needs is missing.

        ``running``: the heat pump mixes the tank, so all heat above the return
        temperature counts, also what isn't warm enough yet. ``reserve_kwh`` is kept
        back everywhere.
        """
        front = front or FrontTracker(pace=1.0)
        top = tank.layers[cfg.dhw_layer]
        return_temp = return_temperature(cfg, tank)
        need = radiator_need(cfg, outdoor) + cfg.radiator_margin
        args = {"need": need, "return_temp": return_temp, "draw_cm": cfg.radiator_draw_cm}
        if running:
            usable = usable_kwh(tank_cfg, tank.layers, **{**args, "need": -math.inf})
        else:
            usable = usable_kwh(tank_cfg, tank.layers, **args, front_cm=front.cm)
        full_temp = cfg.charge_target - cfg.full_margin
        full = usable_kwh(tank_cfg, dict.fromkeys(tank.layers, full_temp), **args)
        if top is None or usable is None or full is None:
            return None
        lukewarm = full * max(0.0, need - return_temp) / (full_temp - return_temp)

        def left(kwh: float) -> float:
            # At pace 0.8 the tank lasts 1/0.8 times as long as its heat / the load says.
            return max(0.0, kwh - cfg.reserve_kwh) / front.pace

        return cls(
            outdoor,
            heat_load_kw(cfg, outdoor),
            need,
            return_temp,
            left(usable),
            left(full),
            top,
            left(lukewarm),
        )


# --- The planner ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Run:
    start: datetime
    end: datetime
    avg_price: float | None


@dataclass(frozen=True, slots=True)
class Plan:
    on_now: bool
    runs: tuple[Run, ...]
    hours_left: float | None  # until a need is broken if it stays off; None: not in horizon
    urgent: bool  # a need is broken already
    unmet: bool  # even running whenever allowed can't keep the needs


def _steps(now: datetime, horizon: timedelta) -> list[tuple[datetime, datetime]]:
    """[now, next quarter), then whole quarters up to the horizon."""
    first_end = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0) + STEP
    steps = [(now, first_end)]
    while steps[-1][1] < now + horizon:
        steps.append((steps[-1][1], steps[-1][1] + STEP))
    return steps


def _hours_left(
    m: Model, cfg: ChargeConfig, now: datetime, steps: Sequence[tuple[datetime, datetime]]
) -> float | None:
    """Until a need is broken if the heat pump stays off."""
    energy, top = m.usable_kwh, m.top
    if energy <= 0 or top < cfg.dhw_min:
        return 0.0
    for start, end in steps:
        h = (end - start) / HOUR
        energy -= m.load_kw * h
        top -= cfg.dhw_cooling_rate * h
        if energy < 0 or top < cfg.dhw_min:
            return (end - now) / HOUR
    return None


def _filled_prices(
    slots: Sequence[Slot], steps: Sequence[tuple[datetime, datetime]]
) -> list[float]:
    """Each step's price; where unknown, that of the day before, or else the average."""
    known = [average_price(slots, s, e) for s, e in steps]
    values = [p for p in known if p is not None] or [s.price for s in slots]
    mean = sum(values) / len(values) if values else UNKNOWN_PRICE
    filled = []
    for (s, e), p in zip(steps, known, strict=True):
        price = p if p is not None else average_price(slots, s - DAY, e - DAY)
        filled.append(mean if price is None else price)
    return filled


class _Path(NamedTuple):  # not a dataclass: a plan makes some 50 000 of them
    """A schedule up to some step, and where it leaves the tank."""

    cost: float
    energy: float
    top: float
    on: bool
    age: int  # steps since the last switch, up to the minimum time that applies
    unmet: bool
    last: _Path | None  # up to the step before


def _cheapest(  # noqa: PLR0913 (all of the planner's state)
    m: Model,
    cfg: ChargeConfig,
    steps: Sequence[tuple[datetime, datetime]],
    prices: Sequence[float],
    *,
    running: bool,
    forced: Sequence[bool],
    blocked: Sequence[bool],
) -> _Path:
    """Dynamic programming over (on/off and for how long, stored heat, top temperature)."""
    min_run = max(1, math.ceil(timedelta(minutes=cfg.min_run_minutes) / STEP))
    min_off = max(1, math.ceil(timedelta(minutes=cfg.min_off_minutes) / STEP))
    top_cap = cfg.charge_target - cfg.full_margin
    span = top_cap - m.return_temp  # how much the water warms from empty to full
    full = max(m.full_kwh, ENERGY_BIN)
    begin = steps[0][0]

    gain_kw = cfg.hp_heat_kw - m.load_kw
    mean_kw = cfg.hp_heat_kw / cfg.hp_cop
    hours = [(end - start) / HOUR for start, end in steps]
    late = [start - begin >= UNMET_AFTER for start, _ in steps]

    def advance(p: _Path, i: int, on: bool) -> _Path:
        h, cost, energy, top = hours[i], p.cost, p.energy, p.top
        if on:
            hotter = span * (min(1.0, energy / full) - 0.5)
            cost += prices[i] * mean_kw * (1 + cfg.cop_loss_per_k * hotter) * h
            if not p.on:
                cost += cfg.start_cost
            energy = min(energy + gain_kw * h, max(full, energy))
            top = max(top, min(top + cfg.dhw_heating_rate * h, top_cap))
        else:
            if p.on and energy < m.lukewarm_kwh:
                energy = 0.0  # stopped too early: the water isn't warm enough to use
            energy -= m.load_kw * h
            top -= cfg.dhw_cooling_rate * h
        unmet = p.unmet
        if energy < 0 or top < cfg.dhw_min:
            cost += SHORTFALL_COST * (max(0.0, -energy) + max(0.0, cfg.dhw_min - top) * h)
            energy = max(0.0, energy)
            unmet = unmet or late[i]
        cost += HOLDING_COST * energy * h
        age = min(p.age + 1, min_run if on else min_off) if on == p.on else 1
        return _Path(cost, energy, top, on, age, unmet, p)

    # Minimum times of the present state are in ``forced`` and ``blocked``.
    first = _Path(0.0, m.usable_kwh, m.top, running, min_run if running else min_off, False, None)
    paths = [first]
    for i in range(len(steps)):
        best: dict[tuple[bool, int, int, int], _Path] = {}
        for p in paths:
            for on in (False, True):
                if p.on and not on and (forced[i] or p.age < min_run):
                    continue
                if on and not p.on and (blocked[i] or p.age < min_off):
                    continue
                q = advance(p, i, on)
                above = int((q.top - cfg.dhw_min) // TOP_BIN)
                key = (on, q.age, round(q.energy / ENERGY_BIN), max(-1, min(TOP_BINS, above)))
                if key not in best or q.cost < best[key].cost:
                    best[key] = q
        paths = list(best.values())
    worth = sum(prices) / len(prices) / cfg.hp_cop  # öre per kWh left in the tank
    return min(paths, key=lambda p: p.cost - worth * p.energy)


def plan(  # noqa: PLR0913 (the limits are keyword-only)
    now: datetime,
    m: Model,
    slots: Sequence[Slot],
    cfg: ChargeConfig,
    *,
    running: bool = False,
    must_run_until: datetime | None = None,
    no_start_before: datetime | None = None,
) -> Plan:
    """The cheapest on/off schedule that keeps the needs, see the module docs.

    ``running``: the heat pump runs now. ``must_run_until``: that run hasn't
    reached its minimum time. ``no_start_before``: the end of the minimum off time
    after the last run (ignored when a need is broken already).
    """
    running = running or must_run_until is not None
    steps = _steps(now, timedelta(hours=cfg.horizon_hours))
    urgent = m.usable_kwh <= 0 or m.top < cfg.dhw_min
    best = _cheapest(
        m,
        cfg,
        steps,
        _filled_prices(slots, steps),
        running=running,
        forced=[must_run_until is not None and s < must_run_until for s, _ in steps],
        blocked=[
            not urgent and no_start_before is not None and s < no_start_before for s, _ in steps
        ],
    )
    on: list[bool] = []
    path: _Path | None = best
    while path is not None and path.last is not None:
        on.append(path.on)
        path = path.last
    on.reverse()
    runs = tuple(
        Run(steps[a][0], steps[b - 1][1], average_price(slots, steps[a][0], steps[b - 1][1]))
        for a, b in _blocks(on)
    )
    return Plan(on[0], runs, _hours_left(m, cfg, now, steps), urgent, best.unmet)


def _blocks(on: Sequence[bool]) -> list[tuple[int, int]]:
    """[start, end) index ranges of consecutive on-steps."""
    blocks, start = [], None
    for i, running in enumerate([*on, False]):
        if running and start is None:
            start = i
        elif not running and start is not None:
            blocks.append((start, i))
            start = None
    return blocks


def _reason(p: Plan, *, running_min_time: bool) -> str:
    if p.on_now:
        if p.urgent:
            return "tank below need"
        if running_min_time:
            return "minimum run time"
        if p.unmet:
            return "can't keep up: running whenever allowed"
        return "planned run"
    if p.runs:
        return "minimum off time" if p.urgent else "waiting for planned run"
    return "no run needed in the horizon"


# --- The controller -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Decision:
    on: bool
    reason: str
    model: Model | None = None
    plan: Plan | None = None


@dataclass(slots=True)
class ChargeController:
    """Decides, tick by tick, whether the heat pump should run.

    With ``follow`` (a dry run: something else switches the heat pump) it plans from
    what the heat pump really does, not from what it would have done itself.
    """

    cfg: ChargeConfig
    frost: FrostConfig
    tank_cfg: TankConfig
    follow: bool = False
    running: bool | None = None  # what we last decided (or saw, with follow); None: first tick
    changed_at: datetime | None = None  # when that started
    front: FrontTracker = field(default_factory=FrontTracker)
    boost_requested: bool = False
    _boost_until: datetime | None = field(default=None, repr=False)

    def request_boost(self) -> None:
        """Run now for at least ``min_run_minutes``, regardless of price."""
        self.boost_requested = True

    def step(
        self,
        now: datetime,
        tank: TankSnapshot,
        outdoor: float | None,
        slots: Sequence[Slot],
        hp: HeatPumpState | None = None,
    ) -> Decision:
        """``outdoor``: best known outdoor temperature; ``hp``: what HeishaMon reports."""
        hp = hp or HeatPumpState()
        if outdoor is None:
            outdoor = self.cfg.outdoor_fallback
            log.debug("No outdoor temperature, assuming %.1f °C", outdoor)
        if self._follows(hp) and hp.on != self.running:
            self.running, self.changed_at = hp.on, now
        is_on = hp.on if hp.on is not None else self.running
        self.front.update(
            now,
            self.tank_cfg,
            tank.layers,
            off=is_on is False,
            need=radiator_need(self.cfg, outdoor) + self.cfg.radiator_margin,
            return_temp=return_temperature(self.cfg, tank),
            load_kw=heat_load_kw(self.cfg, outdoor),
            draw_cm=self.cfg.radiator_draw_cm,
        )
        m = Model.build(self.cfg, self.tank_cfg, tank, outdoor, self.front, running=bool(is_on))
        if m is None:
            # Fail safe: leave the heat pump on, on its own fixed-outlet thermostat.
            return self._set(now, hp, on=True, reason="tank sensors missing: heat pump left on")

        min_run = timedelta(minutes=self.cfg.min_run_minutes)
        min_off = timedelta(minutes=self.cfg.min_off_minutes)
        must_run_until = no_start_before = None
        if self.changed_at is not None and self.running:
            must_run_until = max(self.changed_at + min_run, self._boost_until or now)
            must_run_until = must_run_until if must_run_until > now else None
        elif self.changed_at is not None and self.running is False:
            no_start_before = self.changed_at + min_off

        if self.boost_requested:
            self.boost_requested = False
            self._boost_until = now + min_run
            return self._set(now, hp, on=True, reason="manual boost", model=m)

        if reason := self._frost_reason(now, m, hp.inlet_temp):
            return self._set(now, hp, on=True, reason=reason, model=m)

        if self.running and must_run_until is None and tank_full(self.cfg, tank.layers):
            return self._set(now, hp, on=False, reason="tank full", model=m)

        p = plan(
            now,
            m,
            slots,
            self.cfg,
            running=bool(self.running),
            must_run_until=must_run_until,
            no_start_before=no_start_before,
        )
        reason = _reason(p, running_min_time=must_run_until is not None)
        return self._set(now, hp, on=p.on_now, reason=reason, model=m, plan=p)

    def _follows(self, hp: HeatPumpState) -> bool:
        return self.follow and hp.on is not None

    def _frost_reason(self, now: datetime, m: Model, inlet_temp: float | None) -> str | None:
        """FROST GUARD (opt-in, [frost] enabled = true): a second line of defence.

        The heat pump has its own anti-freeze function; this starts a normal run
        when the water in the outdoor unit gets cold, or when the unit has been
        off for ``max_off_hours`` at ``cold_outdoor`` or below.
        """
        f = self.frost
        if not f.enabled or self.running:
            return None
        if inlet_temp is not None and inlet_temp < f.min_inlet_temp:
            return f"frost guard: inlet {inlet_temp:.1f} °C"
        off_for = None if self.changed_at is None else now - self.changed_at
        if (
            m.outdoor <= f.cold_outdoor
            and off_for is not None
            and off_for >= timedelta(hours=f.max_off_hours)
        ):
            return f"frost guard: off {off_for / HOUR:.1f} h at {m.outdoor:.1f} °C"
        return None

    def _set(  # noqa: PLR0913 (keyword-only)
        self,
        now: datetime,
        hp: HeatPumpState,
        *,
        on: bool,
        reason: str,
        model: Model | None = None,
        plan: Plan | None = None,
    ) -> Decision:
        if on != self.running and not self._follows(hp):
            # The first decision counts as a change too: we don't know what the heat
            # pump did before we started, so the minimum times start from here.
            self.changed_at = now
            self.running = on
        return Decision(on, reason, model, plan)
