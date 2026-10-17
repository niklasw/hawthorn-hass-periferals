"""Command line interface: ``uv run spotprice --help``."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from spotprice.client import DayPrices, PriceCache, SpotPriceClient
from spotprice.sources import SOURCES, PricePoint, SourceError

TZ = ZoneInfo("Europe/Stockholm")
AREAS = ("SE1", "SE2", "SE3", "SE4")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch day-ahead spot prices (öre/kWh).")
    p.add_argument("--area", default="SE3", choices=AREAS)
    p.add_argument(
        "--date",
        type=date.fromisoformat,
        help="delivery day, YYYY-MM-DD (default: today and tomorrow)",
    )
    p.add_argument(
        "--source",
        choices=list(SOURCES),
        action="append",
        help="use only this source (repeat to set fallback order)",
    )
    p.add_argument("--no-cache", action="store_true", help="always fetch from the network")
    p.add_argument("--compare", action="store_true", help="fetch from all sources and diff them")
    p.add_argument("--plot", action="store_true", help="plot prices (needs the 'plot' extra)")
    p.add_argument(
        "--daemon",
        type=int,
        metavar="SECONDS",
        help="keep running, refreshing every SECONDS",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def print_prices(prices: DayPrices) -> None:
    print(f"# {prices.area} {prices.day} from {prices.source}")
    for p in prices.points:
        print(f"{p.start.astimezone(TZ):%Y-%m-%d %H:%M}  {p.ore_per_kwh:8.2f}")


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


def run_once(client: SpotPriceClient, args: argparse.Namespace) -> list[DayPrices]:
    if args.date:
        wanted = [args.date]
    else:
        today = datetime.now(TZ).date()
        wanted = [today, today + timedelta(days=1)]

    found = []
    for day in wanted:
        prices = client.get_day(day, args.area)
        if prices:
            print_prices(prices)
            found.append(prices)
        else:
            print(f"# {args.area} {day}: no prices available (yet)")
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

    if args.daemon:
        while True:
            run_once(client, args)
            time.sleep(args.daemon)

    found = run_once(client, args)
    if args.plot and found:
        plot(found)
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
