"""Spot price sources.

Both sources are public and need no API key. Prices are normalised to
öre/kWh (SEK). Since Oct 2025 the day-ahead market uses 15-minute slots.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
from http import HTTPStatus
from typing import Any, ClassVar

import requests

log = logging.getLogger(__name__)

USER_AGENT = "spotprice/0.1"


class SourceError(Exception):
    """A source failed to deliver usable data (network, HTTP or format error)."""


@dataclass(frozen=True, slots=True)
class PricePoint:
    start: datetime
    end: datetime
    ore_per_kwh: float


class PriceSource(ABC):
    name: ClassVar[str]

    def __init__(self, session: requests.Session | None = None, timeout: float = 10.0) -> None:
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.timeout = timeout

    def fetch(self, day: date, area: str) -> list[PricePoint]:
        """Prices for one delivery day, or an empty list if not yet published."""
        url, params = self._request(day, area)
        data = self._get_json(url, params)
        if data is None:
            return []
        try:
            points = self.parse(data, area)
        except (KeyError, TypeError, ValueError) as e:
            raise SourceError(f"{self.name}: unexpected response format: {e!r}") from e
        return sorted(points, key=lambda p: p.start)

    @abstractmethod
    def _request(self, day: date, area: str) -> tuple[str, dict[str, str]]:
        """Return (url, query params)."""

    @staticmethod
    @abstractmethod
    def parse(data: Any, area: str) -> list[PricePoint]:
        """Convert a decoded JSON response into price points."""

    def _get_json(self, url: str, params: dict[str, str]) -> Any:
        try:
            r = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise SourceError(f"{self.name}: request failed: {e}") from e
        if r.status_code in (HTTPStatus.NOT_FOUND, HTTPStatus.NO_CONTENT):
            log.debug("%s: no data published for %s", self.name, r.url)
            return None
        if r.status_code != HTTPStatus.OK:
            raise SourceError(f"{self.name}: HTTP {r.status_code} for {r.url}")
        try:
            return r.json()
        except requests.JSONDecodeError as e:
            raise SourceError(f"{self.name}: invalid JSON: {e}") from e


class Elprisetjustnu(PriceSource):
    """https://www.elprisetjustnu.se/elpris-api — Swedish areas SE1-SE4 only.

    Response is a list of::

        {"SEK_per_kWh": 0.6131, "EUR_per_kWh": 0.05504, "EXR": 11.139148,
         "time_start": "2026-10-17T00:00:00+02:00", "time_end": "2026-10-17T00:15:00+02:00"}
    """

    name = "elprisetjustnu"
    BASE_URL = "https://www.elprisetjustnu.se/api/v1/prices"

    def _request(self, day: date, area: str) -> tuple[str, dict[str, str]]:
        return f"{self.BASE_URL}/{day:%Y/%m-%d}_{area}.json", {}

    @staticmethod
    def parse(data: Any, area: str) -> list[PricePoint]:
        if not isinstance(data, list):
            raise TypeError(f"expected list, got {type(data).__name__}")
        return [
            PricePoint(
                start=datetime.fromisoformat(item["time_start"]),
                end=datetime.fromisoformat(item["time_end"]),
                ore_per_kwh=float(item["SEK_per_kWh"]) * 100,
            )
            for item in data
        ]


class Nordpool(PriceSource):
    """Nord Pool's public data portal API (the backend of data.nordpoolgroup.com).

    Unofficial but keyless; Nord Pool's official API requires a paid subscription.
    Prices are given in SEK/MWh with UTC timestamps.
    """

    name = "nordpool"
    BASE_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"

    def _request(self, day: date, area: str) -> tuple[str, dict[str, str]]:
        params = {
            "date": day.isoformat(),
            "market": "DayAhead",
            "deliveryArea": area,
            "currency": "SEK",
        }
        return self.BASE_URL, params

    @staticmethod
    def parse(data: Any, area: str) -> list[PricePoint]:
        return [
            PricePoint(
                start=datetime.fromisoformat(entry["deliveryStart"]),
                end=datetime.fromisoformat(entry["deliveryEnd"]),
                ore_per_kwh=float(entry["entryPerArea"][area]) / 10,  # SEK/MWh -> öre/kWh
            )
            for entry in data["multiAreaEntries"]
        ]


SOURCES: dict[str, type[PriceSource]] = {s.name: s for s in (Nordpool, Elprisetjustnu)}
