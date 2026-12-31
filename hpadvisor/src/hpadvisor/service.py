"""MQTT service: ``uv run hpadvisor --config hpadvisor.toml``.

Subscribes to the price schedule, the one-wire tank and pipe sensors, the
outdoor temperature and HeishaMon's state, decides once per tick (see
``hpadvisor.charge``) and switches the heat pump. Publishes its own retained
topics under ``<prefix>/`` (default ``hpadvisor/``):

``hpadvisor/status``        ``online`` / ``offline`` (last will)
``hpadvisor/charge/state``  JSON: decision, reason, the model's numbers, planned runs,
                            learned output and demand
``hpadvisor/tank/state``    JSON: tank layer and pipe temperatures, stored energy

Publish anything (not retained) to ``hpadvisor/charge/boost`` to start a run
right away, regardless of price.

Fail safe: the heat pump is left **on** (its own fixed-outlet thermostat) when
tank sensors are missing, and switched on when hpadvisor stops.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from hpadvisor.charge import ChargeController, Decision, tank_full
from hpadvisor.config import Config
from hpadvisor.heishamon import STATE_TOPICS, CommandSender, HeatPumpState
from hpadvisor.learn import Learner, Sample
from hpadvisor.prices import Slot, parse_schedule
from hpadvisor.tank import Reading, parse_temperature, snapshot, tank_payload

log = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo("Europe/Stockholm")
OUTDOOR_STALE = timedelta(minutes=30)


@dataclass(slots=True)
class Inputs:
    """Latest values from MQTT, written by the network thread."""

    slots: list[Slot] = field(default_factory=list)
    sensors: dict[str, Reading] = field(default_factory=dict)  # by tank layer / pipe name
    outdoor: Reading | None = None
    hp: HeatPumpState = field(default_factory=HeatPumpState)


def _local(t: datetime) -> str:
    return t.astimezone(LOCAL_TZ).isoformat(timespec="minutes")


def _r(x: float | None, digits: int = 1) -> float | None:
    return None if x is None else round(x, digits)


def state_payload(decision: Decision, cfg: Config) -> dict[str, Any]:
    m, p = decision.model, decision.plan
    model: dict[str, float | None] = dict.fromkeys(
        ("outdoor", "load_kw", "radiator_need", "return_temp", "usable_kwh", "full_kwh", "top")
    )
    if m is not None:
        model = {
            "outdoor": _r(m.outdoor),
            "load_kw": _r(m.load_kw, 2),
            "radiator_need": _r(m.need),
            "return_temp": _r(m.return_temp),
            "usable_kwh": _r(m.usable_kwh),
            "full_kwh": _r(m.full_kwh),
            "top": _r(m.top),
        }
    return {
        "on": decision.on,
        "reason": decision.reason,
        "dry_run": cfg.dry_run,
        **model,
        "hours_left": _r(p.hours_left) if p else None,
        "unmet": bool(p and p.unmet),
        "runs": [
            {"start": _local(r.start), "end": _local(r.end), "avg_price": _r(r.avg_price, 2)}
            for r in (p.runs[:6] if p else ())
        ],
    }


def learned_path() -> Path:
    """Where learned estimates are kept: $XDG_CACHE_HOME/hpadvisor (a volume in compose)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "hpadvisor" / "learned.json"


def best_outdoor(inputs: Inputs, now: datetime) -> float | None:
    """The outdoor service's value if fresh, else the heat pump's own sensor."""
    if inputs.outdoor is not None and now - inputs.outdoor.at < OUTDOOR_STALE:
        return inputs.outdoor.temp
    return inputs.hp.outside_temp


class Service:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.inputs = Inputs()
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.controller = ChargeController(cfg.charge, cfg.frost, cfg.tank, follow=cfg.dry_run)
        self.learner = Learner(cfg.learn, cfg.charge.balance_temp, learned_path())

        topics = cfg.topics
        self.status_topic = f"{topics.prefix}/status"
        self.state_topic = f"{topics.prefix}/charge/state"
        self.old_state_topic = f"{topics.prefix}/dhw/state"  # before 2026-12-30
        self.tank_topic = f"{topics.prefix}/tank/state"
        self.sensor_topics = cfg.tank.topics
        self.boost_topic = f"{topics.prefix}/charge/boost"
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
        self._last_on: bool | None = None  # the last decision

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
            self.cfg.topics.outdoor,
            *self.sensor_topics,
            self.boost_topic,
            *(self.main_prefix + name for name in STATE_TOPICS),
        ]
        client.subscribe([(t, 1) for t in dict.fromkeys(subscriptions)])
        client.publish(self.status_topic, "online", qos=1, retain=True)
        client.publish(self.old_state_topic, "", qos=1, retain=True)  # clear the retained DHW state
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
            if topic == self.cfg.topics.outdoor:
                self.inputs.outdoor = (
                    Reading(float(payload), datetime.now(UTC)) if payload else None
                )
            if name := self.sensor_topics.get(topic):
                self.inputs.sensors[name] = Reading(parse_temperature(payload), datetime.now(UTC))
            if topic.startswith(self.main_prefix):
                self.inputs.hp.update(topic.removeprefix(self.main_prefix), payload)
        if topic == self.boost_topic and not retained:  # a retained boost would fire on every start
            log.info("Boost requested")
            self.controller.request_boost()
            self.wake.set()

    def tick(self, now: datetime) -> Decision:
        with self.lock:
            slots = list(self.inputs.slots)
            tank = snapshot(self.cfg.tank, self.inputs.sensors, now)
            hp = replace(self.inputs.hp)  # snapshot
            outdoor = best_outdoor(self.inputs, now)

        tank_state = json.dumps(tank_payload(tank, self.cfg.tank))
        if tank_state != self._last_tank:
            self._publish(self.tank_topic, tank_state, retain=True)
            self._last_tank = tank_state

        pipes = tank.pipes
        self.learner.observe(
            Sample(
                at=now,
                stored_kwh=tank.energy_kwh,
                outdoor=outdoor,
                flow_lpm=hp.flow_lpm,
                supply=pipes.get("heatpump_supply") or hp.outlet_temp,
                ret=pipes.get("heatpump_return") or hp.inlet_temp,
                charging=None
                if hp.on is None
                else hp.on and not tank_full(self.cfg.charge, tank.layers),
            )
        )
        self.controller.cfg = replace(
            self.cfg.charge,
            hp_heat_kw=self.learner.hp_heat_kw(self.cfg.charge.hp_heat_kw),
            load_kw_per_k=self.learner.load_kw_per_k(self.cfg.charge.load_kw_per_k),
        )

        decision = self.controller.step(now, tank, outdoor, slots, hp)
        if decision.on != self._last_on:
            self._last_on = decision.on
            m = decision.model
            log.info(
                "Heat pump %s: %s%s",
                "ON" if decision.on else "OFF",
                decision.reason,
                f" (usable {m.usable_kwh:.1f} kWh, top {m.top:.1f} °C, outdoor {m.outdoor:.1f} °C)"
                if m
                else "",
            )
        self.sender.apply(decision.on, self.cfg.charge.charge_target, hp, now)

        payload = state_payload(decision, self.cfg)
        est = self.learner.est
        payload["heatpump_on"] = hp.on  # what it really does: differs in a dry run
        payload["front_cm"] = _r(self.controller.front.cm, 0)
        payload["front_pace"] = _r(self.controller.front.pace, 2)
        payload["hp_heat_kw"] = _r(self.controller.cfg.hp_heat_kw, 2)
        payload["load_kw_per_k"] = _r(self.controller.cfg.load_kw_per_k, 3)
        payload["learned"] = {
            "hp_heat_kw": _r(est.hp_heat_kw, 2),
            "hp_hours": _r(est.hp_hours),
            "load_kw_per_k": _r(est.load_kw_per_k, 3),
            "load_hours": _r(est.load_hours),
        }
        state = json.dumps(payload)
        if state != self._last_state:
            self._publish(self.state_topic, state, retain=True)
            self._last_state = state
        return decision

    def shutdown(self) -> None:
        # Fail safe: leave the heat pump on its own thermostat when we stop.
        log.info("Stopping: switching the heat pump on")
        with self.lock:
            hp = replace(self.inputs.hp)
        self.sender.apply(True, self.cfg.charge.charge_target, hp, datetime.now(UTC))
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
