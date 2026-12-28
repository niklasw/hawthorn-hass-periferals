"""Command line interface: ``uv run spotprice --help``."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime
from pathlib import Path

from spotprice.client import LOCAL_TZ as TZ
from spotprice.client import DayPrices, PriceCache, SpotPriceClient
from spotprice.config import Settings
from spotprice.sources import SOURCES, PricePoint, SourceError
from spotprice.tariff import Tariff, cost

AREAS = ("SE1", "SE2", "SE3", "SE4")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch day-ahead spot prices (öre/kWh).")
    p.add_argument("--area", default="SE3", choices=AREAS)
    p.add_argument(
        "--date",
        type=date.fromisoformat,
        help="delivery day, YYYY-MM-DD (default: today, and tomorrow once published)",
    )
    p.add_argument(
        "--source",
        choices=list(SOURCES),
        action="append",
        help="use only this source (repeat to set fallback order)",
    )
    p.add_argument(
        "--config",
        type=Path,
        help="TOML config with [[tariff]] to also show totals (default: $SPOTPRICE_CONFIG)",
    )
    p.add_argument("--no-cache", action="store_true", help="always fetch from the network")
    p.add_argument("--compare", action="store_true", help="fetch from all sources and diff them")
    p.add_argument("--plot", action="store_true", help="plot prices (needs the 'plot' extra)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def print_prices(prices: DayPrices, tariffs: tuple[Tariff, ...] = ()) -> None:
    print(f"# {prices.area} {prices.day} from {prices.source}")
    if tariffs:
        print("#                     spot  transfer     total (öre/kWh, total incl. VAT)")
    for p in prices.points:
        line = f"{p.start.astimezone(TZ):%Y-%m-%d %H:%M}  {p.ore_per_kwh:8.2f}"
        if c := cost(tariffs, p.start, p.ore_per_kwh):
            line += f"  {c.transfer:8.2f}  {c.total:8.2f}{'  peak' if c.peak else ''}"
        print(line)


def print_comparison(results: dict[str, list[PricePoint] | SourceError]) -> int:
    series: dict[str, dict[datetime, float]] = {}
    for name, result in results.items():
        if isinstance(result, SourceError):
            print(f"{name}: FAILED ({result})")
        else:
            print(f"{name}: {len(result)} prices")
            series[name] = {p.start: p.ore_per_kwh for p in result}
    if len(series) < 2:  # noqa: PLR2004
        return 1
    (a_name, a), (b_name, b) = list(series.items())[:2]
    common = a.keys() & b.keys()
    if not common:
        print("No overlapping time slots")
        return 1
    diff = max(abs(a[t] - b[t]) for t in common)
    print(f"{len(common)} common slots, max |{a_name} - {b_name}| = {diff:.3f} öre/kWh")
    return 0


def plot(days: list[DayPrices]) -> None:
    try:
        import matplotlib.pyplot as plt  # noqa: PLC0415
        from matplotlib import dates as mdates  # noqa: PLC0415
    except ImportError:
        sys.exit("Plotting needs matplotlib: uv sync --extra plot")

    fig, ax = plt.subplots()
    xs = [mdates.date2num(p.start) for d in days for p in d.points]
    ys = [p.ore_per_kwh for d in days for p in d.points]
    ax.step(xs, ys, where="post", linewidth=2)
    ax.axvline(mdates.date2num(datetime.now(TZ)), color="red", linewidth=1)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %H:%M", tz=TZ))
    ax.set_ylabel("öre/kWh")
    ax.set_title(f"Spot price {days[0].area}")
    ax.grid(visible=True)
    fig.autofmt_xdate()
    plt.show()


def fetch(
    client: SpotPriceClient, args: argparse.Namespace, tariffs: tuple[Tariff, ...] = ()
) -> list[DayPrices]:
    if args.date:
        prices = client.get_day(args.date, args.area)
        found = [prices] if prices else []
    else:
        found = client.get_upcoming(args.area)
    for prices in found:
        print_prices(prices, tariffs)
    if not found:
        print(f"# {args.area}: no prices available (yet)")
    return found


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    names = args.source or list(SOURCES)
    client = SpotPriceClient(
        sources=[SOURCES[n]() for n in names],
        cache=None if args.no_cache else PriceCache(),
    )

    if args.compare:
        return print_comparison(client.compare(args.date or datetime.now(TZ).date(), args.area))

    try:
        tariffs = Settings.load(args.config).tariffs
    except (OSError, ValueError) as e:
        print(f"Bad config: {e}", file=sys.stderr)
        return 2
    found = fetch(client, args, tariffs)
    if args.plot and found:
        plot(found)
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
