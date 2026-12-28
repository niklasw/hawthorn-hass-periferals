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

With a tariff configured (see ``spotprice.config``), each price also carries the
grid transfer fee, energy tax, supplier fee (öre/kWh excl. VAT), whether it is
peak time, and ``total``: what a kWh costs, VAT included::

    {"start": ..., "end": ..., "price": 61.31, "transfer": 80.0, "tax": 36.0,
     "fee": 0.0, "peak": true, "total": 221.64}

``spotprice/SE3/now_total``
    The current total price in öre/kWh incl. VAT. Empty when no tariff covers now.

``spotprice/SE3/now_rank``
    Where the current slot stands among today's slots sorted by price: 0 is the
    cheapest, 95 the dearest (92 or 100 slots on DST days). Ranked on the total
    price when a tariff is configured, else on spot. Each schedule entry also has
    a ``rank`` within its own day.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import signal
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from spotprice.client import LOCAL_TZ, DayPrices, PriceCache, SpotPriceClient
from spotprice.config import Settings
from spotprice.sources import PricePoint
from spotprice.tariff import Tariff, cost

log = logging.getLogger(__name__)

SLOT = timedelta(minutes=15)


class MqttPublish(Protocol):
    """The part of ``paho.mqtt.client.Client`` the publisher uses."""

    def publish(self, topic: str, payload: str, qos: int, retain: bool) -> Any: ...


def day_ranks(day: DayPrices, tariffs: Sequence[Tariff] = ()) -> dict[datetime, int]:
    """Rank of each slot within its day: 0 is the cheapest, ties go to the earlier slot.

    Ranked on the total price when a tariff covers the slot (what a kWh really costs),
    else on spot.
    """

    def value(p: PricePoint) -> float:
        c = cost(tariffs, p.start, p.ore_per_kwh)
        return c.total if c else p.ore_per_kwh

    ordered = sorted(day.points, key=lambda p: (value(p), p.start))
    return {p.start: rank for rank, p in enumerate(ordered)}


def price_entry(p: PricePoint, tariffs: Sequence[Tariff], rank: int) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "start": p.start.astimezone(LOCAL_TZ).isoformat(),
        "end": p.end.astimezone(LOCAL_TZ).isoformat(),
        "price": round(p.ore_per_kwh, 3),
        "rank": rank,
    }
    if c := cost(tariffs, p.start, p.ore_per_kwh):
        entry |= {
            "transfer": round(c.transfer, 3),
            "tax": round(c.tax, 3),
            "fee": round(c.fee, 3),
            "peak": c.peak,
            "total": round(c.total, 3),
        }
    return entry


def schedule_payload(
    days: Sequence[DayPrices], area: str, tariffs: Sequence[Tariff] = ()
) -> dict[str, Any]:
    """``price`` is spot, ``total`` includes transfer, tax, fee and VAT (all öre/kWh).

    ``rank`` orders the slots of each day from cheapest (0), see `day_ranks`.
    """
    prices = []
    for d in days:
        ranks = day_ranks(d, tariffs)
        prices += [price_entry(p, tariffs, ranks[p.start]) for p in d.points]
    return {
        "area": area,
        "unit": "öre/kWh",
        "sources": {d.day.isoformat(): d.source for d in days},
        "prices": prices,
    }


def current_point(days: Sequence[DayPrices], now: datetime) -> PricePoint | None:
    return next((p for d in days for p in d.points if p.start <= now < p.end), None)


def current_rank(
    days: Sequence[DayPrices], point: PricePoint, tariffs: Sequence[Tariff] = ()
) -> int | None:
    day = next((d for d in days if point in d.points), None)
    return day_ranks(day, tariffs)[point.start] if day else None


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
        payload = schedule_payload(days, self.settings.area, self.settings.tariffs)
        self._publish("schedule", json.dumps(payload, ensure_ascii=False))
        point = current_point(days, now)
        self._publish("now", f"{point.ore_per_kwh:.3f}" if point else "")
        rank = current_rank(days, point, self.settings.tariffs) if point else None
        self._publish("now_rank", "" if rank is None else str(rank))
        if self.settings.tariffs:
            c = cost(self.settings.tariffs, point.start, point.ore_per_kwh) if point else None
            self._publish("now_total", f"{c.total:.3f}" if c else "")


def run(settings: Settings, *, once: bool = False) -> None:
    status = f"{settings.prefix}/status"
    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"spotprice-{settings.area}")
    client.will_set(status, "offline", qos=1, retain=True)
    if settings.mqtt.username:
        client.username_pw_set(settings.mqtt.username, settings.mqtt.password)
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
        log.info("Connected to %s:%d", settings.mqtt.host, settings.mqtt.port)
        client.publish(status, "online", qos=1, retain=True)
        connected.set()

    client.on_connect = on_connect
    client.connect_async(settings.mqtt.host, settings.mqtt.port)
    client.loop_start()

    publisher = Publisher(client, SpotPriceClient(cache=PriceCache()), settings)
    try:
        while not connected.wait(timeout=30):
            log.warning("Waiting for MQTT broker at %s:%d", settings.mqtt.host, settings.mqtt.port)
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
    p.add_argument("--config", type=Path, help="TOML config file (default: $SPOTPRICE_CONFIG)")
    p.add_argument("--once", action="store_true", help="publish once and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = Settings.load(args.config)
    except (OSError, ValueError) as e:  # TOMLDecodeError is a ValueError
        log.error("Bad config: %s", e)
        return 2
    if not settings.tariffs:
        log.info("No [[tariff]] configured: publishing spot prices only")
    # Exit through the `finally` above on SIGTERM (systemd stop) as well as Ctrl-C.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with contextlib.suppress(KeyboardInterrupt):
        run(settings, once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
