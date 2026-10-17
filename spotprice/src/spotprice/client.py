"""Fetch prices with source fallback and an on-disk cache."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from spotprice.sources import SOURCES, PricePoint, PriceSource, SourceError

log = logging.getLogger(__name__)


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "spotprice"


@dataclass(frozen=True, slots=True)
class DayPrices:
    day: date
    area: str
    source: str
    points: list[PricePoint]


class PriceCache:
    """One JSON file per area and delivery day. Published prices never change."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or default_cache_dir()

    def _path(self, day: date, area: str) -> Path:
        return self.directory / f"{area}_{day.isoformat()}.json"

    def read(self, day: date, area: str) -> DayPrices | None:
        path = self._path(day, area)
        try:
            raw = json.loads(path.read_text())
            points = [
                PricePoint(
                    start=datetime.fromisoformat(p["start"]),
                    end=datetime.fromisoformat(p["end"]),
                    ore_per_kwh=float(p["ore_per_kwh"]),
                )
                for p in raw["points"]
            ]
            source = str(raw["source"])
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError) as e:
            log.warning("Ignoring unreadable cache file %s: %s", path, e)
            return None
        return DayPrices(day=day, area=area, source=source, points=points)

    def write(self, prices: DayPrices) -> None:
        path = self._path(prices.day, prices.area)
        payload = {
            "source": prices.source,
            "points": [
                {
                    "start": p.start.isoformat(),
                    "end": p.end.isoformat(),
                    "ore_per_kwh": p.ore_per_kwh,
                }
                for p in prices.points
            ],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(path)
        except OSError as e:
            log.warning("Could not write cache file %s: %s", path, e)


class SpotPriceClient:
    """Try each source in order and return the first non-empty result."""

    def __init__(
        self,
        sources: Sequence[PriceSource] | None = None,
        cache: PriceCache | None = None,
    ) -> None:
        self.sources = list(sources) if sources is not None else [s() for s in SOURCES.values()]
        self.cache = cache

    def get_day(self, day: date, area: str = "SE3") -> DayPrices | None:
        """Prices for a delivery day, or None if no source has them (yet)."""
        if self.cache and (cached := self.cache.read(day, area)):
            return cached

        for source in self.sources:
            try:
                points = source.fetch(day, area)
            except SourceError as e:
                log.warning("%s", e)
                continue
            if points:
                result = DayPrices(day=day, area=area, source=source.name, points=points)
                if self.cache:
                    self.cache.write(result)
                return result
            log.info("%s: no prices for %s %s", source.name, area, day)
        return None

    def compare(self, day: date, area: str = "SE3") -> dict[str, list[PricePoint] | SourceError]:
        """Fetch from every source (bypassing the cache) to cross-check them."""
        results: dict[str, list[PricePoint] | SourceError] = {}
        for source in self.sources:
            try:
                results[source.name] = source.fetch(day, area)
            except SourceError as e:
                results[source.name] = e
        return results
