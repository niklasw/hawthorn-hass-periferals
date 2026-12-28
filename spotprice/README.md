# spotprice

Fetches Nordic day-ahead electricity spot prices (öre/kWh, 15-minute slots) from two
independent, keyless sources, falling back from one to the other:

1. **Nord Pool** data portal API (`dataportal-api.nordpoolgroup.com`). This is unofficial; the official API is paid.
2. **elprisetjustnu.se** (SE1–SE4 only)

Tomorrow's prices are published around 13:00 CET; they are not requested before 12:00.
Results are cached per area and day in `$XDG_CACHE_HOME/spotprice` (default `~/.cache/spotprice`).

## MQTT service

`spotprice-mqtt` keeps the prices on the bus as retained topics, so subscribers get the
latest values the moment they connect:

| Topic | Payload |
| --- | --- |
| `spotprice/SE3/schedule` | JSON: all known prices from today 00:00 (plus tomorrow once published) |
| `spotprice/SE3/now` | Current spot price, plain number in öre/kWh, updated every 15 minutes |
| `spotprice/SE3/now_total` | Current total price incl. transfer, tax, fee and VAT (only with a tariff) |
| `spotprice/SE3/now_rank` | Current slot's place among today's slots by price: 0 = cheapest … 95 = dearest |
| `spotprice/SE3/status` | `online` / `offline` (MQTT last will: set by the broker if the service dies) |

```json
{"area": "SE3", "unit": "öre/kWh",
 "sources": {"2026-10-17": "nordpool", "2026-10-18": "nordpool"},
 "prices": [{"start": "2026-10-17T00:00:00+02:00", "end": "2026-10-17T00:15:00+02:00", "price": 61.309}]}
```

With a tariff configured, every price also carries what comes on top of spot. All amounts
are öre/kWh excluding VAT, except `total`, which includes it:

```json
{"start": "2027-01-04T09:00:00+01:00", "end": "2027-01-04T09:15:00+01:00", "price": 50.0,
 "transfer": 80.0, "tax": 36.0, "fee": 7.0, "peak": true, "total": 216.25}
```

`total = (price + transfer + tax + fee) × (1 + vat)`. `price` stays spot only, so older
subscribers keep working.

Every slot also has a `rank` within its own day: 0 for the cheapest, 95 for the dearest
(92 or 100 slots on DST days), ties going to the earlier slot. It ranks on `total` when a tariff
covers the slot, else on spot, so a 22:00 slot with a low transfer fee can rank well below
a 21:45 slot with the same spot price. Use `now_rank` for "only run in the cheapest N
quarters of the day", e.g. car charging.

## Configuration

A TOML file, given with `--config` or `SPOTPRICE_CONFIG`. See
[`spotprice.example.toml`](spotprice.example.toml) for every option. It holds the area,
topic prefix, MQTT broker and the grid tariffs. Each `[[tariff]]` applies from its
`valid_from` date, so next year's prices can be entered in advance. The peak rate applies in
`peak_months` × `peak_weekdays` × `peak_hours` (Vattenfall: November to March, weekdays
06–22). Public holidays are not treated specially.

Environment variables override the file: `MQTT_HOST`, `MQTT_PORT`, `MQTT_USERNAME`,
`MQTT_PASSWORD`, `SPOTPRICE_AREA` and `SPOTPRICE_TOPIC_PREFIX`. Without a file, the defaults
are `localhost:1883`, `SE3`, `spotprice/<area>` and no tariff (spot prices only).

```sh
cp spotprice/spotprice.example.toml spotprice.toml               # edit to taste
uv run spotprice-mqtt --config spotprice.toml          # run until stopped
uv run spotprice-mqtt --config spotprice.toml --once   # publish once and exit
mosquitto_sub -h broker.lan -t 'spotprice/#' -v     # watch it
```

After a reconnect it republishes everything, so retained values come back even if the broker
lost them.

## Command line

```sh
uv run spotprice               # today (+ tomorrow once published), SE3
uv run spotprice --area SE4 --date 2026-10-17
uv run spotprice --config spotprice.toml   # also show transfer fee and total
uv run spotprice --compare     # cross-check the two sources
uv run spotprice --plot        # needs: uv sync --extra plot
```

## As a library

```python
from spotprice import PriceCache, SpotPriceClient

days = SpotPriceClient(cache=PriceCache()).get_upcoming("SE3")
```

Development (from the repo root): `uv run ruff format . && uv run ruff check . && uv run mypy */src */tests && uv run pytest`
