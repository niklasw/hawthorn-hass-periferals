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
| `spotprice/SE3/now` | Current price, plain number in öre/kWh, updated every 15 minutes |
| `spotprice/SE3/status` | `online` / `offline` (MQTT last will: set by the broker if the service dies) |

```json
{"area": "SE3", "unit": "öre/kWh",
 "sources": {"2026-10-17": "nordpool", "2026-10-18": "nordpool"},
 "prices": [{"start": "2026-10-17T00:00:00+02:00", "end": "2026-10-17T00:15:00+02:00", "price": 61.309}]}
```

Configuration is through environment variables: `MQTT_HOST` (default `localhost`), `MQTT_PORT`
(`1883`), `MQTT_USERNAME`, `MQTT_PASSWORD`, `SPOTPRICE_AREA` (`SE3`) and
`SPOTPRICE_TOPIC_PREFIX` (`spotprice/<area>`).

```sh
MQTT_HOST=broker.lan uv run spotprice-mqtt          # run until stopped
MQTT_HOST=broker.lan uv run spotprice-mqtt --once   # publish once and exit
mosquitto_sub -h broker.lan -t 'spotprice/#' -v     # watch it
```

After a reconnect it republishes everything, so retained values come back even if the broker
lost them.

## Command line

```sh
uv run spotprice               # today (+ tomorrow once published), SE3
uv run spotprice --area SE4 --date 2026-10-17
uv run spotprice --compare     # cross-check the two sources
uv run spotprice --plot        # needs: uv sync --extra plot
```

## As a library

```python
from spotprice import PriceCache, SpotPriceClient

days = SpotPriceClient(cache=PriceCache()).get_upcoming("SE3")
```

Development (from the repo root): `uv run ruff format . && uv run ruff check . && uv run mypy spotprice/src spotprice/tests && uv run pytest`
