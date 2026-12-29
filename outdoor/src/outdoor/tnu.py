"""Client for the temperatur.nu API (https://www.temperatur.nu/info/api/).

One request fetches every configured station. Rules from the API docs:

- ``cli`` identifies the client; they ask for an e-mail address.
- The same request at most once every five minutes per client, and unsigned
  clients at most 15 requests per 15 minutes. Breaking this gets the client
  blocked, so the caller must keep its own pace (see ``outdoor.service``).
- ``temp`` is ``"N/A"`` when the station hasn't reported for 30 minutes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)

API_URL = "https://api.temperatur.nu/tnu_1.20.php"
LOCAL_TZ = ZoneInfo("Europe/Stockholm")  # lastUpdate is Swedish local time
USER_AGENT = "hawthorn-peripherals-outdoor/0.1"


class ApiError(Exception):
    """The API answered with an error, e.g. a blocked client."""

    @property
    def blocked(self) -> bool:
        return "block" in str(self).lower() or "too many" in str(self).lower()


@dataclass(frozen=True, slots=True)
class StationReading:
    id: str
    title: str
    temp: float | None
    """None when the station has no current value ("N/A")."""
    updated: datetime | None
    """When temperatur.nu last got a value from the station."""
    message: str = ""
    """temperatur.nu's reason when ``temp`` is missing."""


def parse_response(data: Any) -> list[StationReading]:
    """Parse a ``verbose`` response. Raises ApiError for error answers."""
    if not isinstance(data, dict):
        raise ApiError(f"unexpected response: {str(data)[:200]}")
    if "error" in data:
        raise ApiError(str(data["error"]))
    stations = data.get("stations")
    if not isinstance(stations, list):
        raise ApiError("response has no stations list")
    readings = []
    for s in stations:
        if not isinstance(s, dict) or "id" not in s:
            continue
        message = str(s.get("felmeddelande", ""))
        readings.append(
            StationReading(
                id=str(s["id"]),
                title=str(s.get("title", s["id"])),
                temp=_temp(s.get("temp")),
                updated=_updated(s.get("lastUpdate")),
                message="" if message == "Ok" else message,
            )
        )
    return readings


def _temp(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        t = float(str(value).replace(",", "."))
    except ValueError:  # "N/A"
        return None
    return t if -60 < t < 60 else None  # noqa: PLR2004 (sanity bounds, °C)


def _updated(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=LOCAL_TZ)
    except ValueError:
        return None


def fetch(
    stations: tuple[str, ...], cli: str, session: requests.Session | None = None
) -> list[StationReading]:
    """One request for all ``stations``. Raises ApiError or requests.RequestException."""
    params = {"p": ",".join(stations), "sensor_type": "air", "verbose": "", "cli": cli}
    http = session or requests.Session()
    resp = http.get(API_URL, params=params, timeout=30, headers={"User-Agent": USER_AGENT})
    try:
        data = resp.json()
    except ValueError:
        resp.raise_for_status()
        raise ApiError(f"not JSON (HTTP {resp.status_code})") from None
    readings = parse_response(data)  # error bodies come with 4xx codes too
    resp.raise_for_status()
    missing = set(stations) - {r.id for r in readings}
    if missing:
        log.warning("temperatur.nu doesn't know station(s): %s", ", ".join(sorted(missing)))
    return readings
