"""Accumulator tank and pipe temperatures from one-wire sensors.

An ESP32 publishes each DS18B20 sensor on its own topic as JSON, e.g.
``{"index": 3, "address": "28:37:…", "value": 53.3}`` (a plain number is accepted
too). A missed reading arrives as about -127 °C; values outside a plausible range
are dropped, and a sensor that has not reported for ``stale_after_minutes`` counts
as missing.

The tank is stratified: hot at the top, cool at the bottom. ``layers`` lists its
sensors with their height above the floor; each stands for the slice of the tank
from halfway to the sensor below up to halfway to the sensor above, which gives
a rough stored energy relative to ``energy_ref_temp``. A layer's ``offset`` is
added to its readings, e.g. +1 K for a sensor clamped outside the tank wall.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

MIN_PLAUSIBLE = -40.0  # °C; a DS18B20 dropout reads -127
MAX_PLAUSIBLE = 110.0
WATER_KWH_PER_LITRE_KELVIN = 4.186 / 3600  # ~1 kg per litre


@dataclass(frozen=True, slots=True)
class Layer:
    name: str
    height_cm: float
    topic: str
    offset: float = 0.0  # K added to every reading (a sensor outside the wall reads low)


# Positions from hpadvisor/README-tank-sensors.md.
DEFAULT_LAYERS = (
    Layer("t030", 30, "sensors/T/esp32/2/28:FF:64:1F:5B:C6:70:B8"),  # just above the return lines
    Layer("t095", 95, "sensors/T/esp32/2/28:FF:64:1F:5B:C5:18:4A"),
    Layer("t130", 130, "sensors/T/esp32/2/28:F6:A0:92:54:22:09:22", 1.0),  # clamped: reads ~1 K low
    Layer("t161", 161, "sensors/T/esp32/2/28:37:94:8C:54:22:08:62"),  # top DHW coil
)
DEFAULT_PIPES = {
    "radiator_supply": "sensors/T/esp32/2/28:63:CA:62:54:22:08:FB",
    "radiator_return": "sensors/T/esp32/2/28:17:4E:8A:54:22:08:3E",
    "heatpump_supply": "sensors/T/esp32/2/28:FF:64:1F:5B:CB:F5:82",
    "heatpump_return": "sensors/T/esp32/2/28:FF:64:1F:5B:C7:1E:06",
}


@dataclass(frozen=True, slots=True)
class TankConfig:
    volume_l: float = 750.0
    height_cm: float = 180.0  # water column height, for the stored-energy estimate
    energy_ref_temp: float = 30.0  # °C: stored energy counts heat above this
    stale_after_minutes: float = 15.0
    layers: tuple[Layer, ...] = DEFAULT_LAYERS
    pipes: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_PIPES))

    def validate(self) -> None:
        if not self.layers:
            raise ValueError("[tank] needs at least one layer")
        heights = [layer.height_cm for layer in self.layers]
        if heights != sorted(heights) or len(set(heights)) != len(heights):
            raise ValueError("[[tank.layer]] must be listed bottom to top, at distinct heights")
        if not 0 < heights[-1] <= self.height_cm:
            raise ValueError("tank layer heights must be within 0 < height <= tank height_cm")
        names = [layer.name for layer in self.layers] + list(self.pipes)
        if len(set(names)) != len(names):
            raise ValueError("tank layer and pipe names must be unique")
        if self.volume_l <= 0 or self.stale_after_minutes <= 0:
            raise ValueError("[tank] volume_l and stale_after_minutes must be positive")

    @property
    def topics(self) -> dict[str, str]:
        """Topic -> sensor name, for tank layers and pipes alike."""
        return {layer.topic: layer.name for layer in self.layers} | {
            topic: name for name, topic in self.pipes.items()
        }

    def layer(self, name: str) -> Layer:
        try:
            return next(layer for layer in self.layers if layer.name == name)
        except StopIteration:
            raise ValueError(f"no tank layer named {name!r}") from None


def parse_temperature(payload: str) -> float:
    """°C from a sensor message. Raises ValueError for garbage and dropouts."""
    try:
        data: Any = json.loads(payload)
    except json.JSONDecodeError as e:
        raise ValueError(f"not JSON or a number: {e}") from e
    value = data.get("value") if isinstance(data, dict) else data
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("no numeric temperature")
    temp = float(value)
    if not MIN_PLAUSIBLE < temp < MAX_PLAUSIBLE:
        raise ValueError(f"implausible temperature {temp} (sensor dropout?)")
    return temp


@dataclass(frozen=True, slots=True)
class Reading:
    temp: float
    at: datetime


@dataclass(frozen=True, slots=True)
class TankSnapshot:
    """Fresh temperatures at one moment: None where a sensor is missing or stale."""

    layers: dict[str, float | None]
    pipes: dict[str, float | None]
    energy_kwh: float | None  # stored heat above energy_ref_temp; None unless all layers known

    @property
    def top(self) -> float | None:
        return list(self.layers.values())[-1]


def slices(cfg: TankConfig) -> list[tuple[float, float]]:
    """(bottom, top) in cm of the slice each layer stands for, bottom to top."""
    heights = [layer.height_cm for layer in cfg.layers]
    edges = [0.0, *((a + b) / 2 for a, b in pairwise(heights)), cfg.height_cm]
    return list(pairwise(edges))


def _slice_volumes(cfg: TankConfig) -> list[float]:
    litre_per_cm = cfg.volume_l / cfg.height_cm
    return [(hi - lo) * litre_per_cm for lo, hi in slices(cfg)]


def snapshot(cfg: TankConfig, readings: Mapping[str, Reading], now: datetime) -> TankSnapshot:
    max_age = timedelta(minutes=cfg.stale_after_minutes)

    def fresh(name: str, offset: float = 0.0) -> float | None:
        r = readings.get(name)
        return r.temp + offset if r is not None and now - r.at < max_age else None

    layers = {layer.name: fresh(layer.name, layer.offset) for layer in cfg.layers}
    pipes = {name: fresh(name) for name in cfg.pipes}
    temps = list(layers.values())
    energy = None
    if all(t is not None for t in temps):
        energy = sum(
            v * max(t - cfg.energy_ref_temp, 0) * WATER_KWH_PER_LITRE_KELVIN
            for v, t in zip(_slice_volumes(cfg), temps, strict=True)
            if t is not None
        )
    return TankSnapshot(layers, pipes, energy)


def tank_payload(snap: TankSnapshot, cfg: TankConfig) -> dict[str, Any]:
    def r(t: float | None) -> float | None:
        return None if t is None else round(t, 1)

    return {
        "layers": [
            {"name": layer.name, "height_cm": layer.height_cm, "temp": r(snap.layers[layer.name])}
            for layer in cfg.layers
        ],
        "pipes": {name: r(t) for name, t in snap.pipes.items()},
        "energy_kwh": None if snap.energy_kwh is None else round(snap.energy_kwh, 1),
        "energy_ref_temp": cfg.energy_ref_temp,
    }


def layers_from_toml(raw: Sequence[Mapping[str, Any]]) -> tuple[Layer, ...]:
    layers = []
    for item in raw:
        if unknown := item.keys() - {"name", "height_cm", "topic", "offset"}:
            raise ValueError(f"unknown [[tank.layer]] option(s): {', '.join(sorted(unknown))}")
        try:
            layers.append(
                Layer(
                    str(item["name"]),
                    float(item["height_cm"]),
                    str(item["topic"]),
                    float(item.get("offset", 0.0)),
                )
            )
        except KeyError as e:
            raise ValueError(f"[[tank.layer]] needs {e.args[0]}") from e
    return tuple(layers)
