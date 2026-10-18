"""Publish spot prices on MQTT: ``uv run spotprice-mqtt``.

All topics are retained, so a subscriber gets the latest values as soon as it
connects. With the default prefix ``spotprice/<area>``:

``spotprice/SE3/schedule``
    JSON with every known price from today 00:00 onwards (today, plus tomorrow
    once it is published around 13:00)::

        {"area": "SE3", "unit": "öre/kWh",
         "sources": {"2026-10-17": "nordpool"},
         "prices": [{"start": "2026-10-17T00:00:00+02:00",
                     "end": "2026-10-17T00:15:00+02:00", "price": 61.31}, ...]}

``spotprice/SE3/now``
    The current price in öre/kWh as a plain number, updated every 15 minutes.
    Empty (cleared) when no price is known.

``spotprice/SE3/status``
    ``online`` or ``offline``. ``offline`` is also the MQTT last will, so it is
    set by the broker if the service dies.

Configured through environment variables:

==========================  ===================  ===============================
Variable                    Default              Meaning
==========================  ===================  ===============================
``MQTT_HOST``               ``localhost``        Broker host
``MQTT_PORT``               ``1883``             Broker port
``MQTT_USERNAME``           (none)               Broker user
``MQTT_PASSWORD``           (none)               Broker password
``SPOTPRICE_AREA``          ``SE3``              Price area
``SPOTPRICE_TOPIC_PREFIX``  ``spotprice/<area>``  Topic prefix
==========================  ===================  ===============================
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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from spotprice.client import LOCAL_TZ, DayPrices, PriceCache, SpotPriceClient
from spotprice.sources import PricePoint

log = logging.getLogger(__name__)

SLOT = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Settings:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    area: str = "SE3"
    prefix: str = "spotprice/SE3"

    @classmethod
    def from_env(cls) -> Settings:
        area = os.environ.get("SPOTPRICE_AREA", "SE3")
        return cls(
            host=os.environ.get("MQTT_HOST", "localhost"),
            port=int(os.environ.get("MQTT_PORT", "1883")),
            username=os.environ.get("MQTT_USERNAME") or None,
            password=os.environ.get("MQTT_PASSWORD") or None,
            area=area,
            prefix=os.environ.get("SPOTPRICE_TOPIC_PREFIX", f"spotprice/{area}").rstrip("/"),
        )


class MqttPublish(Protocol):
    """The part of ``paho.mqtt.client.Client`` the publisher uses."""

    def publish(self, topic: str, payload: str, qos: int, retain: bool) -> Any: ...


def schedule_payload(days: Sequence[DayPrices], area: str) -> dict[str, Any]:
    return {
        "area": area,
        "unit": "öre/kWh",
        "sources": {d.day.isoformat(): d.source for d in days},
        "prices": [
            {
                "start": p.start.astimezone(LOCAL_TZ).isoformat(),
                "end": p.end.astimezone(LOCAL_TZ).isoformat(),
                "price": round(p.ore_per_kwh, 3),
            }
            for d in days
            for p in d.points
        ],
    }


def current_point(days: Sequence[DayPrices], now: datetime) -> PricePoint | None:
    return next((p for d in days for p in d.points if p.start <= now < p.end), None)


def seconds_to_next_slot(now: datetime) -> float:
    slot_start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    return (slot_start + SLOT - now).total_seconds()


class Publisher:
    """Publishes retained topics, skipping payloads the broker already has."""

    def __init__(self, mqtt_client: MqttPublish, prices: SpotPriceClient, settings: Settings):
        self.mqtt = mqtt_client
        self.prices = prices
        self.settings = settings
        self._sent: dict[str, str] = {}

    def topic(self, name: str) -> str:
        return f"{self.settings.prefix}/{name}"

    def forget(self) -> None:
        """Resend everything on the next tick, e.g. after a reconnect."""
        self._sent.clear()

    def _publish(self, name: str, payload: str) -> None:
        if self._sent.get(name) == payload:
            return
        self.mqtt.publish(self.topic(name), payload, qos=1, retain=True)
        self._sent[name] = payload
        log.info("Published %s (%d bytes)", self.topic(name), len(payload))

    def tick(self, now: datetime) -> None:
        days = self.prices.get_upcoming(self.settings.area, now)
        if not days:
            log.warning("No prices available for %s", self.settings.area)
        self._publish(
            "schedule", json.dumps(schedule_payload(days, self.settings.area), ensure_ascii=False)
        )
        point = current_point(days, now)
        self._publish("now", f"{point.ore_per_kwh:.3f}" if point else "")


def run(settings: Settings, *, once: bool = False) -> None:
    status = f"{settings.prefix}/status"
    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"spotprice-{settings.area}")
    client.will_set(status, "offline", qos=1, retain=True)
    if settings.username:
        client.username_pw_set(settings.username, settings.password)
    client.reconnect_delay_set(min_delay=1, max_delay=120)

    connected = threading.Event()

    def on_connect(
        client: mqtt.Client,
        userdata: object,
        flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("Connected to %s:%d", settings.host, settings.port)
        client.publish(status, "online", qos=1, retain=True)
        connected.set()

    client.on_connect = on_connect
    client.connect_async(settings.host, settings.port)
    client.loop_start()

    publisher = Publisher(client, SpotPriceClient(cache=PriceCache()), settings)
    try:
        while not connected.wait(timeout=30):
            log.warning("Waiting for MQTT broker at %s:%d", settings.host, settings.port)
        while True:
            if connected.is_set():  # first connect or reconnect: resend all retained topics
                connected.clear()
                publisher.forget()
            now = datetime.now(LOCAL_TZ)
            publisher.tick(now)
            if once:
                break
            # Wake at the next slot boundary, or right away on reconnect.
            connected.wait(timeout=seconds_to_next_slot(now) + 1)
    finally:
        client.publish(status, "offline", qos=1, retain=True).wait_for_publish(timeout=5)
        client.disconnect()
        client.loop_stop()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Publish spot prices to MQTT (see module docs).")
    p.add_argument("--once", action="store_true", help="publish once and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # Exit through the `finally` above on SIGTERM (systemd stop) as well as Ctrl-C.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with contextlib.suppress(KeyboardInterrupt):
        run(Settings.from_env(), once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
