"""Publish the outdoor temperature on MQTT: ``uv run outdoor``.

Fetches the configured temperatur.nu stations every ``interval_minutes`` (one
request for all of them) and combines them, see ``outdoor.combine``. All topics
are retained. With the default prefix ``outdoor``:

``outdoor/temperature``
    °C with one decimal, as a plain number. Kept while no station is usable,
    and cleared (empty) after ``hold_minutes`` without a value.

``outdoor/temperature_1h``
    Mean of the values of the last hour: steadier, for heating curves.

``outdoor/state``
    JSON with how the value was made, and every station's reading::

        {"temperature": 1.4, "method": "pair", "used": ["vistaberg", "hokarangen"],
         "at": "2026-12-29T09:10:00+01:00",
         "stations": [{"id": "ormkarr", "title": "Huddinge/Ormkärr", "temp": 0.5,
                       "updated": "2026-12-29T09:06:12+01:00", "used": false}, ...]}

    ``method`` is ``pair`` (best two of three), ``two``, ``single``, ``disagree``
    or ``none``.

``outdoor/status``
    ``online`` or ``offline`` (also the MQTT last will).

temperatur.nu blocks clients that repeat a request within five minutes, so the
time of the last request is kept in ``$XDG_CACHE_HOME/outdoor/last_request`` and
honoured after a restart; an MQTT reconnect resends the retained topics without
fetching again.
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
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import paho.mqtt.client as mqtt
import requests
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from outdoor.combine import Combined, RunningMean, combine, usable
from outdoor.config import MIN_INTERVAL_MINUTES, Settings
from outdoor.tnu import LOCAL_TZ, ApiError, StationReading, fetch

log = logging.getLogger(__name__)

MAX_BACKOFF = timedelta(hours=1)
BLOCKED_PAUSE = timedelta(hours=1)


class MqttPublish(Protocol):
    """The part of ``paho.mqtt.client.Client`` the service uses."""

    def publish(self, topic: str, payload: str, qos: int, retain: bool) -> Any: ...


def state_payload(
    readings: list[StationReading], result: Combined, now: datetime
) -> dict[str, Any]:
    def station(r: StationReading) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": r.id,
            "title": r.title,
            "temp": r.temp,
            "updated": r.updated.isoformat() if r.updated else None,
            "used": r.id in result.used,
        }
        if r.message:
            entry["message"] = r.message
        return entry

    return {
        "temperature": None if result.temp is None else round(result.temp, 1),
        "method": result.method,
        "used": list(result.used),
        "at": now.isoformat(timespec="seconds"),
        "stations": [station(r) for r in readings],
    }


class Outdoor:
    """Fetches, combines and publishes. `tick` returns when to fetch next."""

    def __init__(
        self,
        mqtt_client: MqttPublish,
        settings: Settings,
        fetcher: Callable[[], list[StationReading]],
    ) -> None:
        self.mqtt = mqtt_client
        self.settings = settings
        self.fetcher = fetcher
        self.mean = RunningMean(timedelta(hours=1))
        self.last_value_at: datetime | None = None
        self.failures = 0
        self._sent: dict[str, str] = {}

    def topic(self, name: str) -> str:
        return f"{self.settings.prefix}/{name}"

    def _publish(self, name: str, payload: str) -> None:
        if self._sent.get(name) == payload:
            return
        self.mqtt.publish(self.topic(name), payload, qos=1, retain=True)
        self._sent[name] = payload
        log.debug("Published %s: %s", self.topic(name), payload[:80])

    def republish(self) -> None:
        """After a reconnect: send the retained topics again, without fetching."""
        for name, payload in self._sent.items():
            self.mqtt.publish(self.topic(name), payload, qos=1, retain=True)

    def tick(self, now: datetime) -> timedelta:
        interval = timedelta(minutes=self.settings.interval_minutes)
        try:
            readings = self.fetcher()
        except ApiError as e:
            if e.blocked:
                log.error("temperatur.nu refuses us: %s. Pausing for an hour.", e)
                self._expire(now)
                return BLOCKED_PAUSE
            delay = self._failed(e, interval)
        except requests.RequestException as e:
            delay = self._failed(e, interval)
        else:
            self.failures = 0
            self._update(readings, now)
            return interval
        self._expire(now)
        return delay

    def _failed(self, error: Exception, interval: timedelta) -> timedelta:
        self.failures += 1
        delay = min(interval * (1 << min(self.failures - 1, 8)), MAX_BACKOFF)
        log.warning("Fetch failed (%d in a row): %s. Next try in %s", self.failures, error, delay)
        return delay

    def _update(self, readings: list[StationReading], now: datetime) -> None:
        s = self.settings
        ok = usable(readings, now, timedelta(minutes=s.max_age_minutes))
        result = combine(ok, s.max_spread)
        if result.temp is not None:
            self.last_value_at = now
            self.mean.add(now, result.temp)
            self._publish("temperature", f"{result.temp:.1f}")
            mean = self.mean.mean(now)
            self._publish("temperature_1h", "" if mean is None else f"{mean:.1f}")
            log.info("%.1f °C (%s: %s)", result.temp, result.method, ", ".join(result.used))
        else:
            log.warning("No outdoor temperature (%s)", result.method)
            self._expire(now)
        payload = state_payload(readings, result, now)
        self._publish("state", json.dumps(payload, ensure_ascii=False))

    def _expire(self, now: datetime) -> None:
        """Clear the temperature once it is older than ``hold_minutes``."""
        hold = timedelta(minutes=self.settings.hold_minutes)
        if self.last_value_at is None or now - self.last_value_at > hold:
            self._publish("temperature", "")
            self._publish("temperature_1h", "")


def pace_file(env: dict[str, str] | None = None) -> Path:
    env = dict(os.environ) if env is None else env
    base = Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "outdoor" / "last_request"


def startup_wait(path: Path, now: datetime) -> float:
    """Seconds to wait so we don't repeat the previous run's request within five minutes."""
    try:
        last = datetime.fromisoformat(path.read_text().strip())
    except (OSError, ValueError):
        return 0.0
    if last.tzinfo is None:
        return 0.0
    left = last + timedelta(minutes=MIN_INTERVAL_MINUTES) - now
    return max(0.0, min(left.total_seconds(), MIN_INTERVAL_MINUTES * 60))


def note_request(path: Path, now: datetime) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(now.isoformat())
    except OSError as e:
        log.warning("Can't record the request time in %s: %s", path, e)


def run(settings: Settings, *, once: bool = False) -> None:
    status = f"{settings.prefix}/status"
    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id="outdoor")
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

    session = requests.Session()
    paced = pace_file()

    def fetcher() -> list[StationReading]:
        note_request(paced, datetime.now(LOCAL_TZ))
        return fetch(settings.stations, settings.cli, session)

    service = Outdoor(client, settings, fetcher)
    try:
        while not connected.wait(timeout=30):
            log.warning("Waiting for MQTT broker at %s:%d", settings.mqtt.host, settings.mqtt.port)
        if wait := startup_wait(paced, datetime.now(LOCAL_TZ)):
            log.info("Last request was recent: waiting %.0f s before the first one", wait)
            time.sleep(wait)
        next_fetch = time.monotonic()
        while True:
            if connected.is_set():  # first connect or reconnect
                connected.clear()
                service.republish()
            left = next_fetch - time.monotonic()
            if left <= 0:
                delay = service.tick(datetime.now(LOCAL_TZ))
                if once:
                    break
                next_fetch = time.monotonic() + delay.total_seconds()
                continue
            connected.wait(timeout=left)
    finally:
        client.publish(status, "offline", qos=1, retain=True).wait_for_publish(timeout=5)
        client.disconnect()
        client.loop_stop()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Publish the outdoor temperature to MQTT.")
    p.add_argument("--config", type=Path, help="TOML config file (default: $OUTDOOR_CONFIG)")
    p.add_argument("--once", action="store_true", help="fetch and publish once, then exit")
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
    log.info("Stations: %s, every %g min", ", ".join(settings.stations), settings.interval_minutes)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with contextlib.suppress(KeyboardInterrupt):
        run(settings, once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
