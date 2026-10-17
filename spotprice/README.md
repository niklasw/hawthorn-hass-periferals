# spotprice

Fetches Nordic day-ahead electricity spot prices (öre/kWh, 15-minute slots) from two
independent, keyless sources, falling back from one to the other:

1. **Nord Pool** data portal API (`dataportal-api.nordpoolgroup.com`). This is unofficial; the official API is paid.
2. **elprisetjustnu.se** (SE1–SE4 only)

Tomorrow's prices are published around 13:00 CET.

```sh
uv sync                        # add --extra plot for matplotlib
uv run spotprice               # today + tomorrow, SE3
uv run spotprice --area SE4 --date 2026-10-17
uv run spotprice --compare     # cross-check the two sources
uv run spotprice --plot
uv run spotprice --daemon 3600
```

Results are cached per area and day in `$XDG_CACHE_HOME/spotprice` (default `~/.cache/spotprice`).

As a library:

```python
from datetime import date
from spotprice import PriceCache, SpotPriceClient

prices = SpotPriceClient(cache=PriceCache()).get_day(date.today(), "SE3")
```

Development (from the repo root): `uv run ruff format . && uv run ruff check . && uv run mypy spotprice/src spotprice/tests && uv run pytest`
