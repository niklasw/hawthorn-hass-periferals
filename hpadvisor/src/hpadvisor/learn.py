"""Learn the heat pump's output and the house's demand from measurements.

The config's ``hp_heat_kw`` and ``load_kw_per_k`` are first guesses; these
running estimates replace them once there is enough data (``[learn]``).

**Heat pump output.** Net over a run: flow x (supply - return) x 4.186 kJ/(kg K),
with HeishaMon's ``Pump_Flow`` and the tank-side pipe sensors (HeishaMon's own
outlet and inlet temperatures when those are missing). Defrosts take heat back from
the tank and count as negative output, also while the compressor pauses for them.

**House demand.** Energy balance of the tank over windows of
``load_window_minutes``: demand = heat delivered - change in stored heat. It works
whether the heat pump runs or not, and includes the tank's losses and hot water
use. A sensor-position error that scales the stored heat scales the demand the
same way, so the hours the tank lasts stay right. Turned into
``load_kw_per_k = demand / (balance_temp - outdoor)``.

Single windows are noisy, even negative: the four sensors see the front between hot
and cold water only when it passes them. The errors cancel over a charge cycle, so
every window counts.

Both are plain averages until ``*_tau_hours`` of data, then exponential moving
averages with that memory. They're kept in a small JSON file so a restart doesn't
forget them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from hpadvisor.config import LearnConfig

log = logging.getLogger(__name__)

KJ_PER_LITRE_KELVIN = 4.186
MIN_FLOW_LPM = 3.0  # below this the pump is off (HeishaMon reads ~0.1 then)
MAX_GAP = timedelta(minutes=5)  # longer between samples: don't integrate across it
MAX_PAUSE = timedelta(minutes=10)  # compressor stops shorter than this are part of the run
FILE_VERSION = 2  # raise when older learned values can't be trusted
MIN_COLD_K = 3.0  # need balance_temp - outdoor at least this to learn load_kw_per_k


@dataclass(slots=True)
class Estimates:
    hp_heat_kw: float | None = None
    hp_hours: float = 0.0  # compressor hours behind hp_heat_kw
    load_kw_per_k: float | None = None
    load_hours: float = 0.0  # hours of windows behind load_kw_per_k


@dataclass(frozen=True, slots=True)
class Sample:
    """What the learner sees each tick; None where unknown."""

    at: datetime
    stored_kwh: float | None  # the whole tank, TankSnapshot.energy_kwh
    outdoor: float | None
    flow_lpm: float | None
    supply: float | None  # heat pump supply / return temperatures
    ret: float | None
    compressor_hz: float | None


def delivered_kw(s: Sample) -> float | None:
    """Heat going into the tank now; 0 when the pump stands still."""
    if s.flow_lpm is None:
        return None
    if s.flow_lpm < MIN_FLOW_LPM:
        return 0.0
    if s.supply is None or s.ret is None:
        return None
    return s.flow_lpm / 60 * KJ_PER_LITRE_KELVIN * (s.supply - s.ret)


def _average(old: float | None, old_h: float, new: float, new_h: float, tau_h: float) -> float:
    """Add ``new``, measured over ``new_h``, to an average of ``old_h`` hours of data.

    A plain mean at first, so the first sample has no more say than any other.
    """
    if old is None:
        return new
    a = min(1.0, new_h / min(old_h + new_h, tau_h))
    return old + a * (new - old)


class Learner:
    def __init__(self, cfg: LearnConfig, balance_temp: float, path: Path | None = None) -> None:
        self.cfg = cfg
        self.balance_temp = balance_temp
        self.path = path
        self.est = self._load()
        self._last: Sample | None = None
        self._pause: tuple[float, float] | None = None  # kWh, hours since the compressor stopped
        self._window: tuple[datetime, float] | None = None  # start, stored kWh
        self._in_kwh = 0.0  # delivered during the window
        self._outdoor_sum = 0.0  # outdoor x hours during the window
        self._saved_at: datetime | None = None

    def hp_heat_kw(self, fallback: float) -> float:
        v, hours = self.est.hp_heat_kw, self.est.hp_hours
        return (
            v
            if self.cfg.enabled and v is not None and v > 0 and hours >= self.cfg.min_hp_hours
            else fallback
        )

    def load_kw_per_k(self, fallback: float) -> float:
        v, hours = self.est.load_kw_per_k, self.est.load_hours
        ok = self.cfg.enabled and v is not None and hours >= self.cfg.min_load_hours
        return v if ok and v is not None and v > 0 else fallback

    def observe(self, s: Sample) -> None:
        last, self._last = self._last, s
        if last is None or not timedelta(0) < s.at - last.at <= MAX_GAP:
            self._window = self._pause = None
            return
        h = (s.at - last.at) / timedelta(hours=1)
        kw = delivered_kw(last)
        self._learn_output(last, kw, h)
        self._learn_load(s, last, kw, h)
        self._maybe_save(s.at)

    def _learn_output(self, last: Sample, kw: float | None, h: float) -> None:
        if kw is None or last.compressor_hz is None:
            self._pause = None
            return
        if last.compressor_hz <= 0:
            # A defrost, or the end of the run? Only known once the compressor restarts.
            if self._pause is not None:
                kwh, hours = self._pause[0] + kw * h, self._pause[1] + h
                self._pause = (kwh, hours) if timedelta(hours=hours) < MAX_PAUSE else None
            return
        kwh, hours = self._pause or (0.0, 0.0)
        self._pause = (0.0, 0.0)
        kwh, hours = kwh + kw * h, hours + h
        e = self.est
        e.hp_heat_kw = _average(e.hp_heat_kw, e.hp_hours, kwh / hours, hours, self.cfg.hp_tau_hours)
        e.hp_hours += hours

    def _learn_load(self, s: Sample, last: Sample, kw: float | None, h: float) -> None:
        if kw is None or last.outdoor is None or s.stored_kwh is None:
            self._window = None
            return
        if self._window is None:
            self._window = (s.at, s.stored_kwh)
            self._in_kwh = self._outdoor_sum = 0.0
            return
        self._in_kwh += kw * h
        self._outdoor_sum += last.outdoor * h
        start, stored0 = self._window
        hours = (s.at - start) / timedelta(hours=1)
        if hours * 60 < self.cfg.load_window_minutes:
            return
        load = (self._in_kwh - (s.stored_kwh - stored0)) / hours
        outdoor = self._outdoor_sum / hours
        self._window = (s.at, s.stored_kwh)
        self._in_kwh = self._outdoor_sum = 0.0
        cold = self.balance_temp - outdoor
        if cold < MIN_COLD_K:
            log.debug("Load window not used: %.2f kW at %.1f °C", load, outdoor)
            return
        e = self.est
        e.load_kw_per_k = _average(
            e.load_kw_per_k, e.load_hours, load / cold, hours, self.cfg.load_tau_hours
        )
        e.load_hours += hours
        log.info("Load %.2f kW at %.1f °C -> load_kw_per_k %.3f", load, outdoor, e.load_kw_per_k)

    def _load(self) -> Estimates:
        if self.path is None or not self.path.exists():
            return Estimates()
        try:
            data = json.loads(self.path.read_text())
            if data.pop("version", 1) != FILE_VERSION:
                log.info("Starting over: %s is from an older version", self.path)
                return Estimates()
            return Estimates(**data)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.warning("Ignoring learned values in %s: %s", self.path, e)
            return Estimates()

    def _maybe_save(self, now: datetime) -> None:
        if self.path is None:
            return
        if self._saved_at is not None and now - self._saved_at < timedelta(minutes=15):
            return
        self._saved_at = now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"version": FILE_VERSION, **asdict(self.est)}))
        except OSError as e:
            log.warning("Can't save learned values to %s: %s", self.path, e)
