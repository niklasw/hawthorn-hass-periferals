from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hpadvisor.config import Config
from hpadvisor.heishamon import CommandSender, HeatPumpState

NOW = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
BASE = "panasonic_heat_pump"


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, topic: str, payload: str) -> None:
        self.sent.append((topic.removeprefix(f"{BASE}/commands/"), payload))


def test_sends_on_change_only() -> None:
    rec = Recorder()
    sender = CommandSender(rec, BASE, dry_run=False)
    hp = HeatPumpState(on=True, z1_request=58, heating_mode=1)
    assert sender.apply(True, 58, hp, NOW) == []  # already so
    sender.apply(False, 58, hp, NOW + timedelta(minutes=1))
    sender.apply(False, 58, hp, NOW + timedelta(minutes=2))
    assert rec.sent == [("SetHeatpump", "0")]
    hp.on = False
    sender.apply(True, 58, hp, NOW + timedelta(minutes=3))
    assert rec.sent[-1] == ("SetHeatpump", "1")


def test_reasserts_when_heat_pump_disagrees() -> None:
    rec = Recorder()
    sender = CommandSender(rec, BASE, dry_run=False)
    hp = HeatPumpState(on=True, z1_request=58, heating_mode=1)
    sender.apply(False, 58, hp, NOW)
    sender.apply(False, 58, hp, NOW + timedelta(minutes=1))  # lost? too soon to repeat
    assert rec.sent == [("SetHeatpump", "0")]
    sender.apply(False, 58, hp, NOW + timedelta(minutes=6))
    assert rec.sent == [("SetHeatpump", "0"), ("SetHeatpump", "0")]
    hp.z1_request = 50  # changed on the panel
    sender.apply(False, 58, hp, NOW + timedelta(minutes=12))
    assert rec.sent[-1] == ("SetZ1HeatRequestTemperature", "58")


def test_outlet_target_only_in_direct_mode() -> None:
    rec = Recorder()
    hp = HeatPumpState(on=True, z1_request=0, heating_mode=0)  # weather curve: a shift
    CommandSender(rec, BASE, dry_run=False).apply(True, 58, hp, NOW)
    assert rec.sent == []


def test_dry_run_sends_nothing() -> None:
    rec = Recorder()
    sender = CommandSender(rec, BASE, dry_run=True)
    hp = HeatPumpState(on=True, z1_request=58, heating_mode=1)
    assert sender.apply(False, 58, hp, NOW) == ["SetHeatpump=0"]  # logged only
    assert sender.apply(False, 58, hp, NOW + timedelta(minutes=10)) == []  # no re-sends
    assert rec.sent == []


def test_heat_pump_state_parsing() -> None:
    hp = HeatPumpState()
    for name, value in [
        ("Heatpump_State", "1"),
        ("Z1_Heat_Request_Temp", "58"),
        ("Main_Inlet_Temp", "34.75"),
        ("Outside_Temp", "-2"),
        ("Heating_Mode", "1"),
        ("Operating_Mode_State", "0"),
    ]:
        hp.update(name, value)
    assert hp == HeatPumpState(True, 58, 34.75, -2, 1, 0)
    with pytest.raises(ValueError):
        hp.update("Main_Inlet_Temp", "x")


def test_example_config_matches_defaults() -> None:
    example = Path(__file__).parents[1] / "hpadvisor.example.toml"
    assert Config.load(example) == Config.load(None)


def test_config_rejects_unknown_old_and_invalid(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    for text, match in [
        ("[charge]\ndhw_min_typo = 41\n", "dhw_min_typo"),
        ("[dhw]\nmin_temp = 45\n", r"\[dhw\] is gone"),
        ("[charge]\ndhw_min = 56\n", "dhw_min"),
        ("[charge]\nradiator_curve = [[15, 30], [-15, 45]]\n", "outdoor increasing"),
        ("[charge]\nradiator_curve = [15, 30]\n", "pairs"),
        ("[charge]\ncharge_target = 65\n", "charge_target"),
        ('[charge]\nradiator_layer = "nope"\n', "nope"),
        ("[frost]\nmax_off_hours = 0\n", "max_off_hours"),
        ("colour = 1\n", "colour"),
    ]:
        path.write_text(text)
        with pytest.raises(ValueError, match=match):
            Config.load(path)
