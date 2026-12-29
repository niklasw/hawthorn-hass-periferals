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

`plan` simulates the next ``horizon_hours`` in 15-minute steps. Whenever either
need would be broken, it switches on the cheapest earlier step that helps, until
nothing is broken. Only steps when the tank has room count: a run charges the tank
and stops, it doesn't hold a full tank (that idles the compressor while the pump
circulates and mixes the tank). Then runs
are stretched to ``min_run_minutes`` and short gaps filled to
``min_off_minutes``. A run grows only while the tank has room, and a new run
starts only once the tank has drained to ``restart_below`` of full (or the top is
near ``dhw_min``): a few full charges rather than many small top-ups. The
decision for now is the plan's first step; `ChargeController` replans every tick
and keeps the minimum times against what was actually done.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise

from hpadvisor.config import ChargeConfig, FrostConfig
from hpadvisor.heishamon import HeatPumpState
from hpadvisor.prices import Slot, average_price
from hpadvisor.tank import WATER_KWH_PER_LITRE_KELVIN, TankConfig, TankSnapshot, slices

log = logging.getLogger(__name__)

STEP = timedelta(minutes=15)
HOUR = timedelta(hours=1)
# A step only starts or extends a run if the tank has room then. Running on a full tank
# just idles the compressor while the pump circulates, mixing the tank.
FULL_SLACK_KWH = 0.5
FULL_SLACK_K = 0.5
# The heat pump's own view of "full": on, but the compressor idle this long.
IDLE_STOP = timedelta(minutes=10)
START_DELAY = timedelta(minutes=5)  # compressor start delay after switching on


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


def usable_kwh(
    tank: TankConfig,
    layers: dict[str, float | None],
    *,
    need: float,
    return_temp: float,
    draw_cm: float,
) -> float | None:
    """Heat the radiators can still get from the tank, None if a sensor is missing."""
    litre_per_cm = tank.volume_l / tank.height_cm
    total = 0.0
    for layer, (lo, hi) in reversed(list(zip(tank.layers, slices(tank), strict=True))):
        if lo >= draw_cm:
            continue  # above the draw point: hot water's, not the radiators'
        temp = layers[layer.name]
        if temp is None:
            return None
        if temp < need:
            break  # the front: everything below is colder still
        litres = (min(hi, draw_cm) - lo) * litre_per_cm
        total += litres * max(temp - return_temp, 0.0) * WATER_KWH_PER_LITRE_KELVIN
    return total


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

    @classmethod
    def build(
        cls, cfg: ChargeConfig, tank_cfg: TankConfig, tank: TankSnapshot, outdoor: float
    ) -> Model | None:
        """None when a tank sensor the model needs is missing."""
        top = tank.layers[cfg.dhw_layer]
        return_temp = tank.pipes.get("radiator_return") or cfg.radiator_return_fallback
        need = radiator_need(cfg, outdoor) + cfg.radiator_margin
        args = {"need": need, "return_temp": return_temp, "draw_cm": cfg.radiator_draw_cm}
        usable = usable_kwh(tank_cfg, tank.layers, **args)
        full_temp = cfg.charge_target - cfg.full_margin
        full = usable_kwh(tank_cfg, dict.fromkeys(tank.layers, full_temp), **args)
        if top is None or usable is None or full is None:
            return None
        return cls(outdoor, heat_load_kw(cfg, outdoor), need, return_temp, usable, full, top)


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


def _simulate(
    m: Model, cfg: ChargeConfig, steps: Sequence[tuple[datetime, datetime]], on: Sequence[bool]
) -> list[tuple[float, float]]:
    """(usable kWh, top °C) at the end of each step."""
    energy, top = m.usable_kwh, m.top
    top_cap = cfg.charge_target - cfg.full_margin
    out = []
    for (start, end), running in zip(steps, on, strict=True):
        h = (end - start) / HOUR
        if running:
            energy = min(energy + (cfg.hp_heat_kw - m.load_kw) * h, max(m.full_kwh, energy))
            top = max(top, min(top + cfg.dhw_heating_rate * h, top_cap))
        else:
            energy -= m.load_kw * h
            top -= cfg.dhw_cooling_rate * h
        out.append((energy, top))
    return out


def _shortfall(state: tuple[float, float], cfg: ChargeConfig) -> float:
    """How far a step's state is below the needs (0 when both are met)."""
    energy, top = state
    return max(0.0, -energy) + max(0.0, cfg.dhw_min - top)


def _first_violation(sim: Sequence[tuple[float, float]], cfg: ChargeConfig) -> int | None:
    return next((i for i, s in enumerate(sim) if _shortfall(s, cfg) > 0), None)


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


def _candidates(  # noqa: PLR0913 (all of the planner's state)
    on: Sequence[bool],
    v: int,
    room: Sequence[bool],
    blocked: Sequence[bool],
    restart: Sequence[bool],
    *,
    gap_steps: int,
    running: bool,
) -> list[int]:
    """Steps that may be switched on to add heat before step ``v``.

    A step next to a run grows it, if the tank has room then. Any other step
    starts a new run: only where ``restart`` (the tank has drained enough, see
    `plan`) and at least ``gap_steps`` from other runs. (`_apply_min_times`
    stretches new runs to the minimum run time afterwards.)
    """
    n = len(on)
    blocks = _blocks(on)
    if running and not on[0]:
        blocks.insert(0, (-1, 0))  # the run in progress (past its minimum) can go on
    edges = {i for a, b in blocks for i in (a - 1, b)}
    found = []
    for i in range(min(v + 1, n)):
        if on[i] or blocked[i]:
            continue
        if i in edges:
            if room[i]:
                found.append(i)
        elif restart[i] and not any(
            0 <= i - b < gap_steps or 0 <= a - (i + 1) < gap_steps for a, b in blocks
        ):
            found.append(i)
    return found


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
    n = len(steps)
    prices = [average_price(slots, s, e) for s, e in steps]
    urgent = m.usable_kwh <= 0 or m.top < cfg.dhw_min
    forced = [must_run_until is not None and s < must_run_until for s, _ in steps]
    blocked = [
        not forced[i] and not urgent and no_start_before is not None and s < no_start_before
        for i, (s, _) in enumerate(steps)
    ]
    idle = _simulate(m, cfg, steps, [False] * n)
    first = _first_violation(idle, cfg)
    hours_left = 0.0 if urgent else None if first is None else (steps[first][1] - now) / HOUR
    gap_steps = math.ceil(timedelta(minutes=cfg.min_off_minutes) / STEP)

    def key(i: int) -> tuple[bool, float, int]:
        price = prices[i]  # unknown prices last; ties go to the later step (less standing loss)
        return (price is None, price or 0.0, -i)

    top_cap = cfg.charge_target - cfg.full_margin
    on = list(forced)
    unmet = False
    for _ in range(n):
        sim = _simulate(m, cfg, steps, on)
        v = _first_violation(sim, cfg)
        if v is None:
            break
        before = _shortfall(sim[v], cfg)
        starts = [(m.usable_kwh, m.top), *sim[:-1]]  # state at the start of each step
        room = [e < m.full_kwh - FULL_SLACK_KWH or t < top_cap - FULL_SLACK_K for e, t in starts]
        # Start a new run only once the tank has drained (or the top needs heat):
        # a few full charges, not many small top-ups.
        restart = [
            e <= cfg.restart_below * m.full_kwh or t < cfg.dhw_min + cfg.dhw_restart_margin
            for e, t in starts
        ]
        options = _candidates(on, v, room, blocked, restart, gap_steps=gap_steps, running=running)
        for i in sorted(options, key=key):
            trial = [*on[:i], True, *on[i + 1 :]]
            if _shortfall(_simulate(m, cfg, steps[: v + 1], trial[: v + 1])[v], cfg) < before:
                on = trial
                break
        else:
            unmet = True  # nothing left that helps: run whenever allowed
            on = [r or not blocked[i] for i, r in enumerate(on)]
            break

    on = _apply_min_times(on, steps, cfg, already_running=running)
    runs = tuple(
        Run(steps[a][0], steps[b - 1][1], average_price(slots, steps[a][0], steps[b - 1][1]))
        for a, b in _blocks(on)
    )
    return Plan(on[0], runs, hours_left, urgent, unmet)


def _apply_min_times(
    on: list[bool],
    steps: Sequence[tuple[datetime, datetime]],
    cfg: ChargeConfig,
    *,
    already_running: bool,
) -> list[bool]:
    """Stretch short runs forward and fill short gaps between runs."""
    min_run = timedelta(minutes=cfg.min_run_minutes)
    min_off = timedelta(minutes=cfg.min_off_minutes)
    on = list(on)
    for _ in range(len(on)):
        blocks = _blocks(on)
        changed = False
        for (_, a_end), (b_start, _) in pairwise(blocks):
            if steps[b_start][0] - steps[a_end][0] < min_off:
                on[a_end:b_start] = [True] * (b_start - a_end)
                changed = True
        for a, b in _blocks(on):
            if a == 0 and already_running:
                continue  # its minimum is kept by must_run_until, counted from its real start
            end = a
            while end < len(on) and steps[end][0] - steps[a][0] < min_run:
                end += 1
            if end > b:
                on[a:end] = [True] * (end - a)
                changed = True
        if not changed:
            break
    return on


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
    """Decides, tick by tick, whether the heat pump should run."""

    cfg: ChargeConfig
    frost: FrostConfig
    tank_cfg: TankConfig
    running: bool | None = None  # what we last decided; None before the first tick
    changed_at: datetime | None = None  # when that started
    boost_requested: bool = False
    _boost_until: datetime | None = field(default=None, repr=False)
    _idle_since: datetime | None = field(default=None, repr=False)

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
        m = Model.build(self.cfg, self.tank_cfg, tank, outdoor)
        if m is None:
            # Fail safe: leave the heat pump on, on its own fixed-outlet thermostat.
            return self._set(now, on=True, reason="tank sensors missing: heat pump left on")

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
            return self._set(now, on=True, reason="manual boost", model=m)

        if reason := self._frost_reason(now, m, hp.inlet_temp):
            return self._set(now, on=True, reason=reason, model=m)

        if self._compressor_idle(now, hp.compressor_hz, min_run):
            return self._set(now, on=False, reason="tank full: compressor idle", model=m)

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
        return self._set(now, on=p.on_now, reason=reason, model=m, plan=p)

    def _compressor_idle(self, now: datetime, hz: float | None, min_run: timedelta) -> bool:
        """The heat pump has been on but its compressor idle for IDLE_STOP: it finds the
        tank full (the inlet is close to the target). Ending the run there stops the
        circulation pump from mixing the tank, even if our model thinks there's room."""
        if not self.running or self.changed_at is None or hz is None or hz > 0:
            self._idle_since = None
            return False
        if self._idle_since is None:
            self._idle_since = now
        ran = now - self.changed_at
        return now - self._idle_since >= IDLE_STOP and ran >= max(min_run, IDLE_STOP + START_DELAY)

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

    def _set(
        self,
        now: datetime,
        *,
        on: bool,
        reason: str,
        model: Model | None = None,
        plan: Plan | None = None,
    ) -> Decision:
        if on != self.running:
            # The first decision counts as a change too: we don't know what the heat
            # pump did before we started, so the minimum times start from here.
            self.changed_at = now
            self.running = on
        return Decision(on, reason, model, plan)
