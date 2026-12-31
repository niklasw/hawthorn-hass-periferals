"""Configuration: a TOML file for behaviour, environment variables for the broker.

See ``hpadvisor.example.toml`` for every option with its default.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Self

from hpadvisor.tank import TankConfig, layers_from_toml


@dataclass(frozen=True, slots=True)
class MqttConfig:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None

    @classmethod
    def from_env(cls) -> Self:
        return cls(
            host=os.environ.get("MQTT_HOST", "localhost"),
            port=int(os.environ.get("MQTT_PORT", "1883")),
            username=os.environ.get("MQTT_USERNAME") or None,
            password=os.environ.get("MQTT_PASSWORD") or None,
        )


@dataclass(frozen=True, slots=True)
class TopicConfig:
    heishamon_base: str = "panasonic_heat_pump"
    spotprice_schedule: str = "spotprice/SE3/schedule"
    outdoor: str = "outdoor/temperature_1h"  # from the outdoor service; falls back to the HP's
    prefix: str = "hpadvisor"


@dataclass(frozen=True, slots=True)
class ChargeConfig:
    """When to run the heat pump to charge the tank. See ``hpadvisor.charge``.

    Temperatures in °C, powers in kW, rates in K/h.
    """

    # Hot water: the top of the tank, where the upper coil sits.
    dhw_layer: str = "t161"
    dhw_min: float = 48.0
    dhw_cooling_rate: float = 0.4  # top layer while off; 0.1-0.35 measured 2026-12-29/31
    dhw_heating_rate: float = 3.0  # top layer while it runs

    # Radiators: the 4-way shunt draws hot water at radiator_draw_cm. It needs at least
    # radiator_need(outdoor) + radiator_margin there, read at radiator_layer.
    radiator_layer: str = "t130"
    radiator_draw_cm: float = 126.0
    radiator_curve: tuple[tuple[float, float], ...] = ((-15.0, 45.0), (15.0, 30.0))
    """(outdoor, needed supply) points, linear in between and flat outside."""
    radiator_margin: float = 2.0
    reserve_kwh: float = 0.8  # start with this much left (~15 min): a new run warms up slowly
    radiator_return_fallback: float = 32.0  # when the radiator return sensor is missing

    # The house: heat load = load_kw_per_k * (balance_temp - outdoor), radiators + floor.
    load_kw_per_k: float = 0.19  # 3.4 kW at -0.7 °C, 2026-12-29/30
    balance_temp: float = 17.0
    outdoor_fallback: float = -5.0  # assumed when no outdoor temperature is known

    # The heat pump while running.
    hp_heat_kw: float = 9.0  # net into the tank, with defrosts
    charge_target: float = 58.0  # fixed outlet temperature (SetZ1HeatRequestTemperature)
    full_margin: float = 3.0  # the tank counts as full at charge_target - full_margin

    hp_cop: float = 2.4  # heat into the tank / electricity, tank side, over a whole charge
    cop_loss_per_k: float = 0.01  # more electricity per K the tank gets fuller (hotter intake)
    start_cost: float = 200.0  # öre per start, for wear and calm: higher gives fewer, longer runs
    min_run_minutes: float = 45.0
    min_off_minutes: float = 45.0
    horizon_hours: float = 24.0

    def validate(self) -> None:
        if not 20 <= self.charge_target <= 60:  # noqa: PLR2004 (Aquarea outlet range)
            raise ValueError("charge_target must be within 20..60 °C")
        if not self.dhw_min < self.charge_target - self.full_margin:
            raise ValueError("dhw_min must be below charge_target - full_margin")
        curve = self.radiator_curve
        if not curve or [x for x, _ in curve] != sorted({x for x, _ in curve}):
            raise ValueError("radiator_curve needs [outdoor, supply] points, outdoor increasing")
        if max(t for _, t in curve) + self.radiator_margin >= self.charge_target:
            raise ValueError("radiator_curve + radiator_margin must stay below charge_target")
        positive = (
            "dhw_cooling_rate",
            "dhw_heating_rate",
            "hp_heat_kw",
            "hp_cop",
            "load_kw_per_k",
            "horizon_hours",
        )
        for name in positive:
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if min(self.start_cost, self.cop_loss_per_k, self.reserve_kwh) < 0:
            raise ValueError("start_cost, cop_loss_per_k and reserve_kwh can't be negative")
        if self.min_run_minutes < 0 or self.min_off_minutes < 0:
            raise ValueError("min_run_minutes and min_off_minutes can't be negative")


@dataclass(frozen=True, slots=True)
class FrostConfig:
    """Extra protection against a frozen outdoor unit. Off unless ``enabled``.

    The heat pump has its own anti-freeze function; this only adds a second
    line: start a run when the water in the unit gets cold, or when the unit has
    been off too long in cold weather.
    """

    enabled: bool = False
    min_inlet_temp: float = 10.0  # HeishaMon Main_Inlet_Temp while off
    cold_outdoor: float = -10.0  # at or below this outdoor temperature ...
    max_off_hours: float = 2.0  # ... never stay off longer than this

    def validate(self) -> None:
        if self.max_off_hours <= 0:
            raise ValueError("[frost] max_off_hours must be positive")


@dataclass(frozen=True, slots=True)
class LearnConfig:
    """Estimates that replace ``hp_heat_kw`` and ``load_kw_per_k``, see ``hpadvisor.learn``."""

    enabled: bool = True
    hp_tau_hours: float = 12.0  # memory of the output average, in hours of charging
    min_hp_hours: float = 1.0  # hours of charging before the learned output is used
    load_window_minutes: float = 60.0  # energy balance over windows this long
    load_tau_hours: float = 72.0  # memory of the demand average
    min_load_hours: float = 6.0  # hours of windows before the learned demand is used

    def validate(self) -> None:
        for name in ("hp_tau_hours", "load_window_minutes", "load_tau_hours"):
            if getattr(self, name) <= 0:
                raise ValueError(f"[learn] {name} must be positive")


@dataclass(frozen=True, slots=True)
class Config:
    dry_run: bool = True
    tick_seconds: float = 60.0
    topics: TopicConfig = field(default_factory=TopicConfig)
    charge: ChargeConfig = field(default_factory=ChargeConfig)
    frost: FrostConfig = field(default_factory=FrostConfig)
    learn: LearnConfig = field(default_factory=LearnConfig)
    tank: TankConfig = field(default_factory=TankConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)

    @classmethod
    def load(cls, path: Path | None) -> Config:
        raw: dict[str, Any] = tomllib.loads(path.read_text()) if path else {}
        if "dhw" in raw:
            raise ValueError(
                "[dhw] is gone: hpadvisor now charges the tank as a whole, see [charge] "
                "in hpadvisor.example.toml"
            )
        if unknown := raw.keys() - {
            "dry_run",
            "tick_seconds",
            "topics",
            "charge",
            "frost",
            "learn",
            "tank",
        }:
            raise ValueError(f"unknown option(s): {', '.join(sorted(unknown))}")
        config = cls(
            dry_run=bool(raw.get("dry_run", True)),
            tick_seconds=float(raw.get("tick_seconds", 60.0)),
            topics=_section(TopicConfig, raw.get("topics", {})),
            charge=_charge(raw.get("charge", {})),
            frost=_section(FrostConfig, raw.get("frost", {})),
            learn=_section(LearnConfig, raw.get("learn", {})),
            tank=_tank(raw.get("tank", {})),
            mqtt=MqttConfig.from_env(),
        )
        config.charge.validate()
        config.frost.validate()
        config.learn.validate()
        config.tank.validate()
        config.tank.layer(config.charge.dhw_layer)  # must exist
        config.tank.layer(config.charge.radiator_layer)
        return config


def _charge(raw: dict[str, Any]) -> ChargeConfig:
    raw = dict(raw)
    if "radiator_curve" in raw:
        try:
            raw["radiator_curve"] = tuple((float(x), float(t)) for x, t in raw["radiator_curve"])
        except (TypeError, ValueError):
            raise ValueError("radiator_curve is a list of [outdoor, supply] pairs") from None
    return _section(ChargeConfig, raw)


def _tank(raw: dict[str, Any]) -> TankConfig:
    raw = dict(raw)
    if "layers" in raw:
        raise ValueError("write tank layers as [[tank.layer]] tables")
    layers = raw.pop("layer", None)
    pipes = raw.pop("pipes", None)
    tank = _section(TankConfig, raw)
    if layers is not None:
        tank = replace(tank, layers=layers_from_toml(layers))
    if pipes is not None:
        tank = replace(tank, pipes={str(k): str(v) for k, v in pipes.items()})
    return tank


def _section[T](cls: type[T], raw: dict[str, Any]) -> T:
    known = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    if unknown := raw.keys() - known:
        raise ValueError(f"unknown {cls.__name__} option(s): {', '.join(sorted(unknown))}")
    return cls(**raw)
