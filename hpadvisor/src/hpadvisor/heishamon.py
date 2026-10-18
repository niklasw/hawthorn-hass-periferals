"""HeishaMon MQTT interface (https://github.com/Egyras/HeishaMon/blob/master/MQTT-Topics.md).

State is read from ``<base>/main/<Topic>``, commands go to ``<base>/commands/<Command>``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hpadvisor.config import DhwConfig

log = logging.getLogger(__name__)

# main/Operating_Mode_State values that include DHW (TOP4).
DHW_MODES = frozenset({3, 4, 5, 6, 8})
DHW_TEMP_RANGE = (40, 75)  # accepted by SetDHWTemp

# State topics we follow, relative to <base>/main/.
STATE_TOPICS = (
    "DHW_Target_Temp",
    "Force_DHW_State",
    "Operating_Mode_State",
    "Sterilization_State",
    "DHW_Heat_Delta",
)


@dataclass(slots=True)
class HeatPumpState:
    """Latest values reported by HeishaMon (None until first seen)."""

    dhw_target_temp: float | None = None
    force_dhw: bool | None = None
    operating_mode: int | None = None
    sterilization: bool | None = None
    dhw_heat_delta: float | None = None

    def update(self, name: str, payload: str) -> None:
        value = float(payload)
        match name:
            case "DHW_Target_Temp":
                self.dhw_target_temp = value
            case "Force_DHW_State":
                self.force_dhw = value == 1
            case "Operating_Mode_State":
                self.operating_mode = int(value)
            case "Sterilization_State":
                self.sterilization = value == 1
            case "DHW_Heat_Delta":
                self.dhw_heat_delta = value

    @property
    def dhw_enabled(self) -> bool | None:
        return None if self.operating_mode is None else self.operating_mode in DHW_MODES


@dataclass(frozen=True, slots=True)
class DhwSettings:
    target_temp: int
    force: bool


def idle_target(cfg: DhwConfig, heat_delta: float | None) -> int:
    """DHW target that makes the heat pump itself reheat at ``min_temp``.

    The heat pump starts heating when the tank drops below target + DHW_Heat_Delta
    (a negative number), so target = min_temp - delta. This is the safety net
    if the advisor stops: the tank never goes much below ``min_temp``.
    """
    delta = heat_delta if heat_delta is not None else cfg.heat_delta_fallback
    target = round(cfg.min_temp - delta)
    lo, hi = DHW_TEMP_RANGE
    if target > cfg.boost_temp:
        log.warning(
            "min_temp %.0f with DHW_Heat_Delta %.0f gives idle target %d above boost_temp; "
            "consider a smaller delta (SetDHWHeatDelta)",
            cfg.min_temp,
            delta,
            target,
        )
    return max(lo, min(target, hi, round(cfg.boost_temp)))


def desired_settings(heating: bool, cfg: DhwConfig, hp: HeatPumpState) -> DhwSettings:
    if heating:
        return DhwSettings(target_temp=round(cfg.boost_temp), force=cfg.use_force_dhw)
    return DhwSettings(target_temp=idle_target(cfg, hp.dhw_heat_delta), force=False)


Publish = Callable[[str, str], None]


class CommandSender:
    """Sends DHW commands on change, and re-sends if the heat pump disagrees.

    A command is repeated at most every ``reassert_after`` while HeishaMon
    reports a different value (lost command, or changed on the panel).
    """

    def __init__(
        self,
        publish: Publish,
        base_topic: str,
        *,
        dry_run: bool,
        reassert_after: timedelta = timedelta(minutes=5),
    ) -> None:
        self._publish = publish
        self.base_topic = base_topic
        self.dry_run = dry_run
        self.reassert_after = reassert_after
        self._sent: dict[str, tuple[str, datetime]] = {}

    def _send(self, command: str, value: str, reported: str | None, now: datetime) -> bool:
        last = self._sent.get(command)
        if last and last[0] == value:
            if reported is None or reported == value or now - last[1] < self.reassert_after:
                return False
            log.warning("Heat pump reports %s=%s, re-sending %s", command, reported, value)
        topic = f"{self.base_topic}/commands/{command}"
        if self.dry_run:
            log.info("DRY RUN: would publish %s = %s", topic, value)
        else:
            log.info("Publishing %s = %s", topic, value)
            self._publish(topic, value)
        self._sent[command] = (value, now)
        return True

    def apply(self, want: DhwSettings, hp: HeatPumpState, now: datetime) -> list[str]:
        """Bring the heat pump to ``want``; returns the commands sent."""
        if hp.sterilization:
            log.info("Sterilisation running, not touching DHW settings")
            return []
        sent = []
        reported_temp = None if hp.dhw_target_temp is None else str(round(hp.dhw_target_temp))
        if self._send("SetDHWTemp", str(want.target_temp), reported_temp, now):
            sent.append(f"SetDHWTemp={want.target_temp}")
        if want.force and hp.dhw_enabled is False:
            log.warning(
                "Operating mode %s has no DHW; SetForceDHW would do nothing", hp.operating_mode
            )
        reported_force = None if hp.force_dhw is None else str(int(hp.force_dhw))
        if self._send("SetForceDHW", str(int(want.force)), reported_force, now):
            sent.append(f"SetForceDHW={int(want.force)}")
        return sent
