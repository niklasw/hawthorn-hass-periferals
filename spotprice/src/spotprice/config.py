"""Configuration for ``spotprice-mqtt``: a TOML file, overridden by environment variables.

See ``spotprice.example.toml`` for every option. Environment variables win over
the file, so secrets (``MQTT_PASSWORD``) can stay out of it:

==========================  ===================  ===============================
Variable                    File option          Default
==========================  ===================  ===============================
``SPOTPRICE_CONFIG``        (path to the file)   none: built-in defaults
``SPOTPRICE_AREA``          ``area``             ``SE3``
``SPOTPRICE_TOPIC_PREFIX``  ``topic_prefix``     ``spotprice/<area>``
``MQTT_HOST``               ``mqtt.host``        ``localhost``
``MQTT_PORT``               ``mqtt.port``        ``1883``
``MQTT_USERNAME``           ``mqtt.username``    none
``MQTT_PASSWORD``           ``mqtt.password``    none
==========================  ===================  ===============================
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from pathlib import Path
from typing import Any

from spotprice.tariff import Tariff


@dataclass(frozen=True, slots=True)
class MqttConfig:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None


@dataclass(frozen=True, slots=True)
class Settings:
    area: str = "SE3"
    prefix: str = "spotprice/SE3"
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    tariffs: tuple[Tariff, ...] = ()

    @classmethod
    def load(cls, path: Path | None = None, env: Mapping[str, str] | None = None) -> Settings:
        """Read ``path`` (or ``$SPOTPRICE_CONFIG``), then apply environment overrides."""
        env = os.environ if env is None else env
        if path is None and env.get("SPOTPRICE_CONFIG"):
            path = Path(env["SPOTPRICE_CONFIG"])
        raw: dict[str, Any] = tomllib.loads(path.read_text()) if path else {}
        _check_keys("top level", raw, {"area", "topic_prefix", "mqtt", "tariff"})

        mqtt_raw = dict(raw.get("mqtt", {}))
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

        area = env.get("SPOTPRICE_AREA") or str(raw.get("area", "SE3"))
        prefix = env.get("SPOTPRICE_TOPIC_PREFIX") or str(
            raw.get("topic_prefix", f"spotprice/{area}")
        )
        tariffs = tuple(_tariff(t) for t in raw.get("tariff", []))
        starts = [t.valid_from for t in tariffs]
        if len(set(starts)) != len(starts):
            raise ValueError("two [[tariff]] entries have the same valid_from")
        return cls(area=area, prefix=prefix.rstrip("/"), mqtt=mqtt, tariffs=tariffs)


def _check_keys(where: str, raw: Mapping[str, Any], known: set[str]) -> None:
    if unknown := raw.keys() - known:
        raise ValueError(f"unknown option(s) in {where}: {', '.join(sorted(unknown))}")


def _tariff(raw: dict[str, Any]) -> Tariff:
    _check_keys("[[tariff]]", raw, {f.name for f in fields(Tariff)})
    missing = {"valid_from", "transfer_peak", "transfer_low"} - raw.keys()
    if missing:
        raise ValueError(f"[[tariff]] needs {', '.join(sorted(missing))}")
    if not isinstance(raw["valid_from"], date) or isinstance(raw["valid_from"], datetime):
        raise ValueError("[[tariff]] valid_from must be a TOML date, e.g. 2027-01-01")
    args = dict(raw)
    for key in ("peak_months", "peak_weekdays", "peak_hours"):
        if key in args:
            args[key] = tuple(int(x) for x in args[key])
    if "peak_hours" in args and len(args["peak_hours"]) != 2:  # noqa: PLR2004
        raise ValueError("[[tariff]] peak_hours is [start, end], e.g. [6, 22]")
    for key in ("transfer_peak", "transfer_low", "energy_tax", "supplier_fee", "vat"):
        if key in args:
            args[key] = float(args[key])
    tariff = Tariff(**args)
    tariff.validate()
    return tariff
