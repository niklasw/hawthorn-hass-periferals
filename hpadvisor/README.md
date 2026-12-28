# hpadvisor

Cost-optimising advisor for a Panasonic Aquarea heat pump, talking to
[HeishaMon](https://github.com/Egyras/HeishaMon) over MQTT. It reads prices from the
`spotprice-mqtt` service and heats the hot water tank in the cheapest windows.

**Status: first version, domestic hot water (DHW) only, dry-run by default.** Space
heating (radiators) is not handled yet.

## Tank sensors

The 750 l accumulator tank has four one-wire sensors at different heights, and there are
four more on the radiator and heat pump pipes (positions in
[README-tank-sensors.md](README-tank-sensors.md), the system in
[README-system.md](README-system.md)). They are listed in `[tank]` in the config, bottom to
top, with their MQTT topics. Readings outside −40…110 °C, for example a −127 dropout, are
dropped. A sensor that has not reported for `stale_after_minutes` counts as missing.

`hpadvisor/tank/state` shows every layer and pipe, plus the stored energy: heat above
`energy_ref_temp`, with each layer standing for the slice of the tank halfway to its
neighbours.

```json
{"layers": [{"name": "t030", "height_cm": 30.0, "temp": 53.3}, …,
            {"name": "t161", "height_cm": 161.0, "temp": 49.1}],
 "pipes": {"radiator_supply": 35.1, "radiator_return": 32.1,
           "heatpump_supply": 57.2, "heatpump_return": 45.4},
 "energy_kwh": 19.6, "energy_ref_temp": 30.0}
```

Hot water is planned on `dhw.tank_layer` (default `t161`, the upper coil).

## How DHW scheduling works

The tank cools at roughly `cooling_rate` °C/h (losses plus typical use). The advisor
plans the next heating run between two times:

- **earliest**: when the tank has cooled `min_reheat` below `boost_temp` (no short top-ups);
- **deadline**: when the tank is predicted to reach `min_temp`.

Among those start times it picks the one with the lowest average price over the run
(length from `heating_rate`). The price is each slot's `total` from spotprice: spot plus grid
transfer, energy tax and fee, incl. VAT. So a run avoids peak-tariff hours (weekdays 06–22 in
winter) unless spot is cheap enough to make up for it. Without a tariff in spotprice it falls
back to the spot price. `avg_price` in `hpadvisor/dhw/state` is on the same basis. When the run starts it sends `SetDHWTemp=boost_temp` and
`SetForceDHW=1`. When the tank reaches `boost_temp` (or after `max_run_hours`) it sends
`SetForceDHW=0` and sets the idle target.

**Fail safe.** The idle target is `min_temp - DHW_Heat_Delta`. The heat pump reheats by
itself when the tank drops below *target + delta*, so with the advisor stopped, crashed or
offline, the heat pump's own thermostat still keeps the tank at about `min_temp`. The
advisor also falls back to idle when the tank temperature is stale (that sensor missing for
`tank.stale_after_minutes`), and leaves DHW alone
while sterilisation runs.

Commands are sent on change and re-sent (at most every 5 minutes) if HeishaMon reports a
different value, e.g. after a lost command.

## MQTT

| Direction | Topic | |
| --- | --- | --- |
| in | `spotprice/SE3/schedule` | price schedule from `spotprice-mqtt` |
| in | `sensors/T/esp32/2/<address>` | one-wire tank layer and pipe temperatures (`[tank]` in the config) |
| in | `panasonic_heat_pump/main/{DHW_Target_Temp, Force_DHW_State, Operating_Mode_State, Sterilization_State, DHW_Heat_Delta}` | heat pump state |
| in | `hpadvisor/dhw/boost` | publish anything (not retained) to start a run now, ignoring price |
| out | `panasonic_heat_pump/commands/SetDHWTemp`, `.../SetForceDHW` | only when not in dry-run |
| out | `hpadvisor/dhw/state` | retained JSON: decision, reason, next planned run |
| out | `hpadvisor/tank/state` | retained JSON: tank layer and pipe temperatures, stored energy |
| out | `hpadvisor/status` | retained `online` / `offline` (last will) |

## Running

```sh
cp hpadvisor/hpadvisor.example.toml hpadvisor.toml     # edit to taste
MQTT_HOST=broker.lan uv run hpadvisor --config hpadvisor.toml          # dry run
MQTT_HOST=broker.lan uv run hpadvisor --config hpadvisor.toml --no-dry-run
mosquitto_sub -h broker.lan -t 'hpadvisor/#' -v
mosquitto_pub -h broker.lan -t hpadvisor/dhw/boost -m 1                # hot water now
```

A boost heats to `boost_temp`, so it ends at once if the tank is already there.

On start the advisor sets the idle target straight away, and on a clean stop (SIGTERM,
Ctrl-C) mid-run it ends the run first.

Watch `hpadvisor/dhw/state` and the `DRY RUN: would publish` log lines for a while before
going live.

**Before going live**, check on the heat pump:

- the operating mode includes DHW (`Operating_Mode_State` 3, 4, 5, 6 or 8), otherwise
  `SetForceDHW` has no effect;
- `DHW_Heat_Delta` gives a sensible idle target: `min_temp - delta` should stay at or below
  `boost_temp` (with the defaults, delta between -2 and -10).

## Tuning

`cooling_rate` and `heating_rate` came from the old prototype and are guesses. Home Assistant
keeps long-term statistics of the tank sensors: after a few days, overnight cooling of `t161`
gives `cooling_rate`, and a run's slope gives `heating_rate`.
