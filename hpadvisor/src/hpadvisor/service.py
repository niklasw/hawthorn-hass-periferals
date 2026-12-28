"""MQTT service: ``uv run hpadvisor --config hpadvisor.toml``.

Subscribes to the price schedule, the one-wire tank and pipe sensors and
HeishaMon's state, decides once per tick and sends HeishaMon commands. Publishes
its own retained topics under ``<prefix>/`` (default ``hpadvisor/``):

``hpadvisor/status``      ``online`` / ``offline`` (last will)
``hpadvisor/dhw/state``   JSON: current decision, reason and next planned run
``hpadvisor/tank/state``  JSON: tank layer and pipe temperatures, stored energy

Publish anything (not retained) to ``hpadvisor/dhw/boost`` to start a hot
water run right away, regardless of price.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import signal
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from hpadvisor.config import Config
from hpadvisor.dhw import Decision, DhwController
from hpadvisor.heishamon import (
    STATE_TOPICS,
    CommandSender,
    DhwSettings,
    HeatPumpState,
    desired_settings,
)
from hpadvisor.prices import Slot, parse_schedule
from hpadvisor.tank import Reading, TankSnapshot, parse_temperature, snapshot, tank_payload

log = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo("Europe/Stockholm")


@dataclass(slots=True)
class Inputs:
    """Latest values from MQTT, written by the network thread."""

    slots: list[Slot] = field(default_factory=list)
    sensors: dict[str, Reading] = field(default_factory=dict)  # by tank layer / pipe name
    hp: HeatPumpState = field(default_factory=HeatPumpState)


def _local(t: datetime) -> str:
    return t.astimezone(LOCAL_TZ).isoformat(timespec="minutes")


def state_payload(
    decision: Decision, want: DhwSettings, tank_temp: float | None, cfg: Config
) -> dict[str, Any]:
    plan = decision.plan
    return {
        "heating": decision.heating,
        "reason": decision.reason,
        "dry_run": cfg.dry_run,
        "tank_temp": tank_temp,
        "dhw_target": want.target_temp,
        "force_dhw": want.force,
        "next_run": plan
        and {
            "start": _local(plan.start),
            "end": _local(plan.end),
            "deadline": _local(plan.deadline),
            "avg_price": None if plan.avg_price is None else round(plan.avg_price, 2),
        },
    }


def dhw_temperature(tank: TankSnapshot, cfg: Config) -> float | None:
    """The tank temperature hot water is planned on, None if that sensor is stale."""
    return tank.layers[cfg.dhw.tank_layer]


class Service:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.inputs = Inputs()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.controller = DhwController(cfg.dhw)

        topics = cfg.topics
        self.status_topic = f"{topics.prefix}/status"
        self.state_topic = f"{topics.prefix}/dhw/state"
        self.tank_topic = f"{topics.prefix}/tank/state"
        self.sensor_topics = cfg.tank.topics
        self.boost_topic = f"{topics.prefix}/dhw/boost"
        self.main_prefix = f"{topics.heishamon_base}/main/"

        self.client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id="hpadvisor")
        self.client.will_set(self.status_topic, "offline", qos=1, retain=True)
        if cfg.mqtt.username:
            self.client.username_pw_set(cfg.mqtt.username, cfg.mqtt.password)
        self.client.reconnect_delay_set(min_delay=1, max_delay=120)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        self.sender = CommandSender(self._publish, topics.heishamon_base, dry_run=cfg.dry_run)
        self._last_state = ""
        self._last_tank = ""

    def _publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
        self.client.publish(topic, payload, qos=1, retain=retain)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: object,
        flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("Connected to %s:%d", self.cfg.mqtt.host, self.cfg.mqtt.port)
        subscriptions = [
            self.cfg.topics.spotprice_schedule,
            *self.sensor_topics,
            self.boost_topic,
            *(self.main_prefix + name for name in STATE_TOPICS),
        ]
        client.subscribe([(t, 1) for t in dict.fromkeys(subscriptions)])
        client.publish(self.status_topic, "online", qos=1, retain=True)
        self._last_state = self._last_tank = ""  # republish state after (re)connect

    def _on_message(self, client: mqtt.Client, userdata: object, msg: mqtt.MQTTMessage) -> None:
        payload = msg.payload.decode(errors="replace").strip()
        try:
            self._handle(msg.topic, payload, retained=bool(msg.retain))
        except ValueError as e:
            log.warning("Ignoring %s = %r: %s", msg.topic, payload[:80], e)

    def _handle(self, topic: str, payload: str, *, retained: bool) -> None:
        with self.lock:
            if topic == self.cfg.topics.spotprice_schedule:
                self.inputs.slots = parse_schedule(payload)
                log.debug("Got %d price slots", len(self.inputs.slots))
            if name := self.sensor_topics.get(topic):
                self.inputs.sensors[name] = Reading(parse_temperature(payload), datetime.now(UTC))
            if topic.startswith(self.main_prefix):
                self.inputs.hp.update(topic.removeprefix(self.main_prefix), payload)
        if topic == self.boost_topic and not retained:  # a retained boost would fire on every start
            log.info("Manual boost requested")
            self.controller.request_boost()
            self.wake.set()

    def tick(self, now: datetime) -> Decision:
        with self.lock:
            slots = list(self.inputs.slots)
            tank = snapshot(self.cfg.tank, self.inputs.sensors, now)
            hp = replace(self.inputs.hp)  # snapshot

        tank_state = json.dumps(tank_payload(tank, self.cfg.tank))
        if tank_state != self._last_tank:
            self._publish(self.tank_topic, tank_state, retain=True)
            self._last_tank = tank_state

        dhw_temp = dhw_temperature(tank, self.cfg)
        was_heating = self.controller.heating
        decision = self.controller.step(now, dhw_temp, slots)
        if decision.heating != was_heating:
            log.info(
                "%s heating run: %s (tank %s °C)",
                "Starting" if decision.heating else "Ending",
                decision.reason,
                dhw_temp,
            )
        want = desired_settings(decision.heating, self.cfg.dhw, hp)
        self.sender.apply(want, hp, now)

        state = json.dumps(state_payload(decision, want, dhw_temp, self.cfg))
        if state != self._last_state:
            self._publish(self.state_topic, state, retain=True)
            self._last_state = state
        return decision

    def shutdown(self) -> None:
        if self.controller.heating:
            log.info("Stopping: ending heating run")
            with self.lock:
                hp = replace(self.inputs.hp)
            self.sender.apply(desired_settings(False, self.cfg.dhw, hp), hp, datetime.now(UTC))
        self.client.publish(self.status_topic, "offline", qos=1, retain=True).wait_for_publish(5)
        self.client.disconnect()
        self.client.loop_stop()

    def run(self, *, once: bool = False) -> None:
        log.info(
            "Starting hpadvisor (%s) against %s:%d",
            "DRY RUN" if self.cfg.dry_run else "LIVE",
            self.cfg.mqtt.host,
            self.cfg.mqtt.port,
        )
        self.client.connect_async(self.cfg.mqtt.host, self.cfg.mqtt.port)
        self.client.loop_start()
        try:
            # Give retained messages (prices, HeishaMon state) a moment to arrive.
            self.wake.wait(timeout=5)
            while True:
                self.wake.clear()
                self.tick(datetime.now(UTC))
                if once:
                    break
                self.wake.wait(timeout=self.cfg.tick_seconds)
        finally:
            self.shutdown()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Cost-optimising heat pump advisor (see README).")
    p.add_argument("--config", type=Path, help="TOML config file (default: built-in defaults)")
    p.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="log HeishaMon commands instead of sending them (overrides the config file)",
    )
    p.add_argument("--once", action="store_true", help="run one tick and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    try:
        cfg = Config.load(args.config)
    except (OSError, ValueError) as e:
        log.error("Bad config: %s", e)
        return 2
    if args.dry_run is not None:
        cfg = replace(cfg, dry_run=args.dry_run)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with contextlib.suppress(KeyboardInterrupt):
        Service(cfg).run(once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
