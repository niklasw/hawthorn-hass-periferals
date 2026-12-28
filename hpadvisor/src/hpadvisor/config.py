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
    prefix: str = "hpadvisor"


@dataclass(frozen=True, slots=True)
class DhwConfig:
    """Hot water (DHW) tank scheduling. Temperatures in °C, rates in °C/h."""

    tank_layer: str = "t161"  # the [[tank.layer]] to plan hot water on: the top coil
    min_temp: float = 40.0
    boost_temp: float = 50.0
    cooling_rate: float = 2.0
    heating_rate: float = 10.0
    min_reheat: float = 5.0
    done_margin: float = 0.5
    max_run_hours: float = 2.0
    use_force_dhw: bool = True
    heat_delta_fallback: float = -5.0

    def validate(self) -> None:
        if not 40 <= self.min_temp < self.boost_temp <= 75:  # noqa: PLR2004 (HeishaMon limits)
            raise ValueError("need 40 <= min_temp < boost_temp <= 75")
        if self.cooling_rate <= 0 or self.heating_rate <= 0:
            raise ValueError("cooling_rate and heating_rate must be positive")
        if not 0 < self.min_reheat <= self.boost_temp - self.min_temp:
            raise ValueError("need 0 < min_reheat <= boost_temp - min_temp")


@dataclass(frozen=True, slots=True)
class Config:
    dry_run: bool = True
    tick_seconds: float = 60.0
    topics: TopicConfig = field(default_factory=TopicConfig)
    dhw: DhwConfig = field(default_factory=DhwConfig)
    tank: TankConfig = field(default_factory=TankConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)

    @classmethod
    def load(cls, path: Path | None) -> Config:
        raw: dict[str, Any] = tomllib.loads(path.read_text()) if path else {}
        config = cls(
            dry_run=bool(raw.get("dry_run", True)),
            tick_seconds=float(raw.get("tick_seconds", 60.0)),
            topics=_section(TopicConfig, raw.get("topics", {})),
            dhw=_section(DhwConfig, raw.get("dhw", {})),
            tank=_tank(raw.get("tank", {})),
            mqtt=MqttConfig.from_env(),
        )
        config.dhw.validate()
        config.tank.validate()
        config.tank.layer(config.dhw.tank_layer)  # must exist
        return config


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
