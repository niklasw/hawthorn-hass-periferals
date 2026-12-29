"""HeishaMon MQTT interface (https://github.com/Egyras/HeishaMon/blob/master/MQTT-Topics.md).

State is read from ``<base>/main/<Topic>``, commands go to ``<base>/commands/<Command>``.
hpadvisor uses two commands:

``SetHeatpump`` 1/0
    The whole unit on or off. Off stops the circulation pump too, which keeps the
    tank stratified between runs (in fixed outlet mode the pump otherwise keeps
    circulating ~13 l/min while the compressor idles, mixing the tank).
``SetZ1HeatRequestTemperature``
    In fixed outlet ("direct") mode: the outlet temperature, ``charge_target``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

# State topics we follow, relative to <base>/main/.
STATE_TOPICS = (
    "Heatpump_State",
    "Z1_Heat_Request_Temp",
    "Main_Inlet_Temp",
    "Outside_Temp",
    "Heating_Mode",
    "Operating_Mode_State",
    "Pump_Flow",
    "Main_Outlet_Temp",
    "Compressor_Freq",
)
DIRECT_HEATING_MODE = 1  # Heating_Mode: 0 = weather compensation curve, 1 = direct (fixed)


@dataclass(slots=True)
class HeatPumpState:
    """Latest values reported by HeishaMon (None until first seen)."""

    on: bool | None = None
    z1_request: float | None = None
    inlet_temp: float | None = None
    outside_temp: float | None = None
    heating_mode: int | None = None
    operating_mode: int | None = None
    flow_lpm: float | None = None
    outlet_temp: float | None = None
    compressor_hz: float | None = None

    def update(self, name: str, payload: str) -> None:
        value = float(payload)
        match name:
            case "Heatpump_State":
                self.on = value == 1
            case "Z1_Heat_Request_Temp":
                self.z1_request = value
            case "Main_Inlet_Temp":
                self.inlet_temp = value
            case "Outside_Temp":
                self.outside_temp = value
            case "Heating_Mode":
                self.heating_mode = int(value)
            case "Operating_Mode_State":
                self.operating_mode = int(value)
            case "Pump_Flow":
                self.flow_lpm = value
            case "Main_Outlet_Temp":
                self.outlet_temp = value
            case "Compressor_Freq":
                self.compressor_hz = value


Publish = Callable[[str, str], None]


class CommandSender:
    """Sends commands on change, and re-sends if the heat pump disagrees.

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
        self._warned_mode = False

    def _send(self, command: str, value: str, reported: str | None, now: datetime) -> bool:
        last = self._sent.get(command)
        if reported == value and (last is None or last[0] == value):
            self._sent.setdefault(command, (value, now))
            return False  # already so
        if last and last[0] == value:
            if self.dry_run or reported is None or now - last[1] < self.reassert_after:
                return False  # (a dry run never changes what the heat pump reports)
            log.warning("Heat pump reports %s=%s, re-sending %s", command, reported, value)
        topic = f"{self.base_topic}/commands/{command}"
        if self.dry_run:
            log.info("DRY RUN: would publish %s = %s", topic, value)
        else:
            log.info("Publishing %s = %s", topic, value)
            self._publish(topic, value)
        self._sent[command] = (value, now)
        return True

    def apply(self, on: bool, target: float, hp: HeatPumpState, now: datetime) -> list[str]:
        """Bring the heat pump to ``on`` with outlet ``target``; returns the commands sent."""
        mode = hp.heating_mode
        if mode is not None and mode != DIRECT_HEATING_MODE and not self._warned_mode:
            log.warning(
                "Heating_Mode is %s, not direct (fixed outlet): the outlet target is a "
                "curve shift there, so only SetHeatpump is sent",
                hp.heating_mode,
            )
            self._warned_mode = True
        sent = []
        want = str(int(on))
        reported = None if hp.on is None else str(int(hp.on))
        if self._send("SetHeatpump", want, reported, now):
            sent.append(f"SetHeatpump={want}")
        if hp.heating_mode in (None, DIRECT_HEATING_MODE):
            want = str(round(target))
            reported = None if hp.z1_request is None else str(round(hp.z1_request))
            if self._send("SetZ1HeatRequestTemperature", want, reported, now):
                sent.append(f"SetZ1HeatRequestTemperature={want}")
        return sent
