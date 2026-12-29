import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hpadvisor.config import Config
from hpadvisor.tank import (
    Layer,
    Reading,
    TankConfig,
    parse_temperature,
    snapshot,
    tank_payload,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
CFG = TankConfig()  # 750 l, 180 cm, layers at 30/95/130/161 cm


def esp(value: object) -> str:
    return json.dumps({"index": 0, "address": "28:37:94:8C:54:22:08:62", "value": value})


def test_parse_temperature() -> None:
    assert parse_temperature(esp(53.3)) == 53.3
    assert parse_temperature("41.5") == 41.5  # plain numbers too
    for bad in [
        esp(-127),
        esp(-127.0),
        esp(85.0 + 100),
        esp("x"),
        esp(None),
        esp(True),
        "{}",
        "n/a",
    ]:
        with pytest.raises(ValueError):
            parse_temperature(bad)


def test_snapshot_marks_stale_sensors_missing() -> None:
    readings = {
        "t030": Reading(44.0, NOW - timedelta(minutes=1)),
        "t161": Reading(53.0, NOW - timedelta(minutes=20)),  # older than 15 min
        "radiator_supply": Reading(35.9, NOW),
    }
    snap = snapshot(CFG, readings, NOW)
    assert snap.layers == {"t030": 44.0, "t095": None, "t130": None, "t161": None}
    assert snap.top is None
    assert snap.pipes["radiator_supply"] == 35.9
    assert snap.pipes["heatpump_supply"] is None
    assert snap.energy_kwh is None  # needs every layer


def test_layer_offset_is_added() -> None:
    readings = {"t130": Reading(53.6, NOW)}  # clamped outside: reads ~1 K low
    assert snapshot(CFG, readings, NOW).layers["t130"] == pytest.approx(54.6)


def test_stored_energy() -> None:
    readings = {name: Reading(40.0, NOW) for name in ("t030", "t095", "t130", "t161")}
    snap = snapshot(CFG, readings, NOW)
    # whole tank 10 K above the 30 °C reference: 750 l * 10 K * 4.186 kJ/(kg K), plus
    # t130's +1 K offset over its slice (112.5-145.5 cm)
    t130_litres = 33 * 750 / 180
    assert snap.energy_kwh == pytest.approx((750 * 10 + t130_litres) * 4.186 / 3600)
    payload = tank_payload(snap, CFG)
    assert payload["energy_kwh"] == 8.9
    assert [layer["height_cm"] for layer in payload["layers"]] == [30, 95, 130, 161]


def test_layers_must_be_ordered_and_named_uniquely() -> None:
    a, b = Layer("a", 30, "t/a"), Layer("b", 95, "t/b")
    with pytest.raises(ValueError, match="bottom to top"):
        TankConfig(layers=(b, a)).validate()
    with pytest.raises(ValueError, match="unique"):
        TankConfig(layers=(a,), pipes={"a": "t/x"}).validate()


def test_config_tank_section(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text(
        """
[charge]
dhw_layer = "top"
radiator_layer = "bottom"
[tank]
stale_after_minutes = 5
[[tank.layer]]
name = "bottom"
height_cm = 20
topic = "t/bottom"
[[tank.layer]]
name = "top"
height_cm = 150
topic = "t/top"
[tank.pipes]
radiator_supply = "t/rs"
"""
    )
    cfg = Config.load(path)
    assert [layer.name for layer in cfg.tank.layers] == ["bottom", "top"]
    assert cfg.tank.topics == {"t/bottom": "bottom", "t/top": "top", "t/rs": "radiator_supply"}
    assert cfg.tank.stale_after_minutes == 5

    path.write_text('[charge]\ndhw_layer = "nope"\n')
    with pytest.raises(ValueError, match="nope"):
        Config.load(path)
    path.write_text('[[tank.layer]]\nname = "x"\nheight_cm = 10\n')
    with pytest.raises(ValueError, match="topic"):
        Config.load(path)


def test_deployed_config_loads() -> None:
    deployed = Path(__file__).parents[2] / "deploy" / "config" / "hpadvisor.toml"
    assert Config.load(deployed).tank == TankConfig()
