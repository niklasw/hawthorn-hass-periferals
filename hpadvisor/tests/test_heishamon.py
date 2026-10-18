from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hpadvisor.config import Config, DhwConfig
from hpadvisor.heishamon import CommandSender, DhwSettings, HeatPumpState, idle_target

NOW = datetime(2026, 10, 18, 10, 0, tzinfo=UTC)
BASE = "panasonic_heat_pump"


@pytest.mark.parametrize(("delta", "target"), [(None, 45), (-2, 42), (-8, 48), (-12, 50)])
def test_idle_target_makes_heat_pump_reheat_at_min_temp(delta: float | None, target: int) -> None:
    assert idle_target(DhwConfig(), delta) == target  # -12 is capped at boost_temp


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, topic: str, payload: str) -> None:
        self.sent.append((topic.removeprefix(f"{BASE}/commands/"), payload))


def test_sends_on_change_only() -> None:
    rec = Recorder()
    sender = CommandSender(rec, BASE, dry_run=False)
    hp = HeatPumpState()
    sender.apply(DhwSettings(50, force=True), hp, NOW)
    sender.apply(DhwSettings(50, force=True), hp, NOW + timedelta(minutes=10))
    assert rec.sent == [("SetDHWTemp", "50"), ("SetForceDHW", "1")]
    sender.apply(DhwSettings(45, force=False), hp, NOW + timedelta(minutes=11))
    assert rec.sent[2:] == [("SetDHWTemp", "45"), ("SetForceDHW", "0")]


def test_reasserts_when_heat_pump_disagrees() -> None:
    rec = Recorder()
    sender = CommandSender(rec, BASE, dry_run=False)
    hp = HeatPumpState(dhw_target_temp=45, force_dhw=False)
    want = DhwSettings(45, force=False)
    sender.apply(want, hp, NOW)
    hp.dhw_target_temp = 55  # someone turned it up on the panel
    sender.apply(want, hp, NOW + timedelta(minutes=1))
    assert len(rec.sent) == 2  # too soon to repeat
    sender.apply(want, hp, NOW + timedelta(minutes=6))
    assert rec.sent[-1] == ("SetDHWTemp", "45")


def test_dry_run_and_sterilisation_send_nothing() -> None:
    rec = Recorder()
    CommandSender(rec, BASE, dry_run=True).apply(DhwSettings(50, True), HeatPumpState(), NOW)
    sterilising = HeatPumpState(sterilization=True)
    CommandSender(rec, BASE, dry_run=False).apply(DhwSettings(50, True), sterilising, NOW)
    assert rec.sent == []


def test_heat_pump_state_parsing() -> None:
    hp = HeatPumpState()
    hp.update("Operating_Mode_State", "4")
    hp.update("Force_DHW_State", "1")
    hp.update("DHW_Heat_Delta", "-5")
    assert hp.dhw_enabled
    assert hp.force_dhw
    assert hp.dhw_heat_delta == -5
    hp.update("Operating_Mode_State", "0")
    assert hp.dhw_enabled is False


def test_example_config_matches_defaults() -> None:
    example = Path(__file__).parents[1] / "hpadvisor.example.toml"
    assert Config.load(example) == Config.load(None)


def test_config_rejects_unknown_and_invalid(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text("[dhw]\nmin_temp_typo = 41\n")
    with pytest.raises(ValueError, match="min_temp_typo"):
        Config.load(path)
    path.write_text("[dhw]\nmin_temp = 55\n")
    with pytest.raises(ValueError, match="min_temp"):
        Config.load(path)
