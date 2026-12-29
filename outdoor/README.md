# outdoor

The outdoor temperature for the heat pump, from nearby private weather stations on
[temperatur.nu](https://www.temperatur.nu/), published on MQTT.

There is no thermometer of our own: a good reading is hard to get (sun, shade, walls).
Instead it takes three stations nearby and trusts the two that agree best:

| Usable stations | Result | `method` |
| --- | --- | --- |
| 3 or more | mean of the two closest to each other | `pair` |
| 2 | their mean, if within `max_spread` (3 K) | `two` |
| 2, further apart | no value: can't tell which one is wrong | `disagree` |
| 1 | that one | `single` |
| 0 | no value | `none` |

A station is usable if it has a value no older than `max_age_minutes` (30).
temperatur.nu itself reports "N/A" for stations silent for 30 minutes. Without a
value, the last temperature stays published for `hold_minutes` (60), then is cleared.

```sh
uv run outdoor --config outdoor.example.toml --once -v   # one fetch, publish, exit
```

## MQTT topics (retained)

| Topic | Payload |
| --- | --- |
| `outdoor/temperature` | °C, one decimal, e.g. `1.4`. Empty when unknown. |
| `outdoor/temperature_1h` | mean of the last hour's values: steadier, for heating curves |
| `outdoor/state` | JSON: value, `method`, stations used, and each station's reading and update time |
| `outdoor/status` | `online` / `offline` (MQTT last will) |

## Config

See [`outdoor.example.toml`](outdoor.example.toml): stations, interval, `max_spread` and so on.
Environment variables override the file: `OUTDOOR_CLI`, `MQTT_HOST`, `MQTT_PORT`,
`MQTT_USERNAME`, `MQTT_PASSWORD`, and `OUTDOOR_CONFIG` for the file itself.

Station ids are the last part of the station's address on temperatur.nu, e.g.
`ormkarr` for https://www.temperatur.nu/ormkarr.html.

## Playing nice with temperatur.nu

The [API rules](https://www.temperatur.nu/info/api/):

- **Same request at most once every five minutes**, and unsigned clients at most
  15 requests per 15 minutes, or the client gets blocked. One request fetches all
  stations, every `interval_minutes` (10, never below 5). After a failure it waits
  longer each time (up to an hour), and an hour if temperatur.nu says we're blocked.
  The time of the last request is kept in `$XDG_CACHE_HOME/outdoor/last_request`, so
  a restart within five minutes waits before asking again. An MQTT reconnect resends
  the retained topics without fetching.
- **`cli` identifies the client**: they ask for your e-mail address, so they can
  contact you instead of just blocking. It goes only to temperatur.nu (over HTTPS).
  This repo is public, so set it in `deploy/.env` as `OUTDOOR_CLI`, not in a config file.
- The data is temperatur.nu's and its station owners': credit them if it is shown
  anywhere public. Commercial use needs an agreement.
