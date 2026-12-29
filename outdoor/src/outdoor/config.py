"""Configuration for ``outdoor``: a TOML file, overridden by environment variables.

See ``outdoor.example.toml`` for every option. Environment variables win over the
file, so personal values (``OUTDOOR_CLI``, ``MQTT_PASSWORD``) can stay out of it:

=====================  ===================  ===============================
Variable               File option          Default
=====================  ===================  ===============================
``OUTDOOR_CONFIG``     (path to the file)   none: built-in defaults
``OUTDOOR_CLI``        ``cli``              ``hawthorn-peripherals``
``MQTT_HOST``          ``mqtt.host``        ``localhost``
``MQTT_PORT``          ``mqtt.port``        ``1883``
``MQTT_USERNAME``      ``mqtt.username``    none
``MQTT_PASSWORD``      ``mqtt.password``    none
=====================  ===================  ===============================
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

# temperatur.nu: "the same request no more often than every five minutes".
MIN_INTERVAL_MINUTES = 5.0


@dataclass(frozen=True, slots=True)
class MqttConfig:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    stations: tuple[str, ...] = ("ormkarr", "hokarangen", "vistaberg")
    cli: str = "hawthorn-peripherals"
    """Identifies us to temperatur.nu, which asks for an e-mail address. Put a
    personal value in ``.env`` (``OUTDOOR_CLI``), not in a committed file."""
    interval_minutes: float = 10.0
    max_spread: float = 3.0
    """Two stations further apart than this (K) don't confirm each other."""
    max_age_minutes: float = 30.0
    """Ignore a station whose last reading is older than this."""
    hold_minutes: float = 60.0
    """Keep publishing the last value this long when no station is usable, then clear it."""
    prefix: str = "outdoor"
    mqtt: MqttConfig = field(default_factory=MqttConfig)

    def validate(self) -> None:
        if not self.stations:
            raise ValueError("stations must name at least one temperatur.nu station")
        if len(set(self.stations)) != len(self.stations):
            raise ValueError("stations has duplicates")
        if not self.cli.strip():
            raise ValueError("cli must not be empty")
        if self.interval_minutes < MIN_INTERVAL_MINUTES:
            raise ValueError(
                f"interval_minutes must be at least {MIN_INTERVAL_MINUTES:g} "
                "(temperatur.nu blocks clients that ask more often)"
            )
        for name in ("max_spread", "max_age_minutes", "hold_minutes"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")

    @classmethod
    def load(cls, path: Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
        """Read ``path`` (or ``$OUTDOOR_CONFIG``), then apply environment overrides."""
        env = os.environ if env is None else env
        if path is None and env.get("OUTDOOR_CONFIG"):
            path = Path(env["OUTDOOR_CONFIG"])
        raw: dict[str, Any] = tomllib.loads(path.read_text()) if path else {}
        known = {f.name for f in fields(cls)} - {"prefix"} | {"topic_prefix"}
        _check_keys("top level", raw, known)

        mqtt_raw = dict(raw.pop("mqtt", {}))
        _check_keys("[mqtt]", mqtt_raw, {f.name for f in fields(MqttConfig)})
        for key, var in [
            ("host", "MQTT_HOST"),
            ("port", "MQTT_PORT"),
            ("username", "MQTT_USERNAME"),
            ("password", "MQTT_PASSWORD"),
        ]:
            if env.get(var):
                mqtt_raw[key] = env[var]
        mqtt = MqttConfig(
            host=str(mqtt_raw.get("host", "localhost")),
            port=int(mqtt_raw.get("port", 1883)),
            username=mqtt_raw.get("username") or None,
            password=mqtt_raw.get("password") or None,
        )

        args: dict[str, Any] = {}
        if "stations" in raw:
            stations = raw["stations"]
            if not isinstance(stations, list) or not all(isinstance(s, str) for s in stations):
                raise ValueError('stations must be a list of station ids, e.g. ["ormkarr"]')
            args["stations"] = tuple(s.strip() for s in stations)
        if cli := env.get("OUTDOOR_CLI") or raw.get("cli"):
            args["cli"] = str(cli)
        for key in ("interval_minutes", "max_spread", "max_age_minutes", "hold_minutes"):
            if key in raw:
                args[key] = float(raw[key])
        if "topic_prefix" in raw:
            args["prefix"] = str(raw["topic_prefix"]).rstrip("/")
        settings = cls(mqtt=mqtt, **args)
        settings.validate()
        return settings


def _check_keys(where: str, raw: Mapping[str, Any], known: set[str]) -> None:
    if unknown := raw.keys() - known:
        raise ValueError(f"unknown option(s) in {where}: {', '.join(sorted(unknown))}")
