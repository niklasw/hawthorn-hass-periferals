# hpadvisor

Cost-optimising control of a Panasonic Aquarea heat pump (WH-MXC12J9E8, 12 kW T-CAP),
talking to [HeishaMon](https://github.com/Egyras/HeishaMon) over MQTT. The heat pump charges a
750 l stratified accumulator tank, which feeds both the radiators (via a 4-way shunt) and the
hot water coils. hpadvisor switches the heat pump on in cheap hours and off in between, so the
tank covers the house through the dear ones.

**Status: dry-run by default.** The model's numbers are first guesses from one test; watch
`hpadvisor/charge/state` and tune them (see [Tuning](#tuning)).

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

The layers are corrected by their `offset` (+1 K for `t130`, clamped outside the wall).

## How it decides

**On or off, nothing in between.** The heat pump runs in fixed outlet mode at
`charge_target` (58 °C). Idling it with a lower target doesn't help: the circulation pump keeps
running at ~13 l/min while the compressor waits, which turns the whole tank over every hour
and mixes away the stratification. Switched off (`SetHeatpump 0`) the pump stops too. On
2026-12-29 an hour off left the top three layers within 0.4 K, while the cold radiator return
filled the tank from the bottom (-13.5 K there). The heat pump also draws from the bottom,
so a stratified tank gives it colder intake and a better COP (~2.4 instead of ~1.8).

**What the tank must deliver** (`[charge]` in the config):

- *Radiators.* The shunt draws at `radiator_draw_cm` (~126 cm) and needs at least
  `radiator_need(outdoor) + radiator_margin` there. `radiator_curve` gives the need: 45 °C at
  -15 °C, 30 °C at +15 °C, linear in between. The heat left for them is the water below the draw
  point that is still that warm, counted down to the radiator return temperature
  (`usable_kwh` in `hpadvisor/charge/state`). The house uses it at
  `load_kw_per_k * (balance_temp - outdoor)`: 3.4 kW at about -1 °C.
- *Hot water.* The top layer (`dhw_layer`, the upper coil) must stay at or above `dhw_min`
  (48 °C). It cools at `dhw_cooling_rate` while off, and warms at `dhw_heating_rate` during a run.

**The plan.** Every tick it simulates the next `horizon_hours` in 15-minute steps: while off
the stored heat falls by the load, and while running it rises by `hp_heat_kw` minus the load,
up to a full tank (all at `charge_target - full_margin`). Wherever a need would be broken, it
switches on the cheapest earlier step that helps, until nothing is broken. Ties go to the
later step. Two rules keep the runs few and full:

- a run only grows while the tank has room: holding a full tank would just idle the
  compressor while the pump circulates and mixes the tank;
- a new run only starts once the usable heat is down to `restart_below` (half) of a full
  tank, or the top is within `dhw_restart_margin` of `dhw_min`, and at least
  `min_off_minutes` from other runs.

Then runs are stretched to `min_run_minutes`, and gaps shorter than `min_off_minutes` are
filled. The decision for now is the plan's first step. The minimum
times also hold against what was actually done: a run continues for its minimum time, and a new
one waits out the minimum off time, unless a need is already broken.

If the heat pump can't keep up (its output below the load), it runs whenever allowed
(`unmet: true` in the state).

**The heat pump's own view of full.** A run also ends, once past its minimum time, when the
heat pump has been on but its compressor idle for 10 minutes: its inlet is close to the target,
so the tank is full as far as it can tell, whatever the model says.

## Learning

`hp_heat_kw` and `load_kw_per_k` in the config are starting values. hpadvisor measures both and
uses the measured values once there's enough data (`[learn]`):

- **Heat pump output**, while the compressor runs: flow x (supply - return) x 4.186, with
  HeishaMon's `Pump_Flow` and the tank-side pipe sensors. Defrosts count as negative output.
- **House demand**, from the tank's energy balance over hour-long windows: heat delivered minus
  the change in stored heat. It works whether the heat pump runs or not (so also during the dry
  run), and includes the tank's losses and hot water use. If a sensor position is off, the stored
  heat is off by some factor, and the learned demand by the same factor, so the hours the tank
  lasts still come out right.

Both are plain averages at first, then moving averages (`hp_tau_hours`, `load_tau_hours`), saved in
`$XDG_CACHE_HOME/hpadvisor/learned.json` (a volume on the Pi), and shown in
`hpadvisor/charge/state`. To start over, delete that file, or the volume.

The outdoor temperature is the 1-hour mean from the `outdoor` service, or the heat pump's own
sensor when that's stale (30 min), or `outdoor_fallback`.

**Fail safe.** The safe state is *on*: the heat pump then heats on its own fixed-outlet
thermostat, as before hpadvisor. It is left on when a tank sensor it needs is missing, and
switched on when hpadvisor stops (SIGTERM, Ctrl-C). If hpadvisor crashes, `hpadvisor/status`
goes `offline` (MQTT last will): a Home Assistant automation should then switch the heat pump
on.

**Frost guard** (`[frost]`, off unless `enabled = true`). The heat pump has its own
anti-freeze function; this is a second line. It starts a normal run when the water in the unit
(`Main_Inlet_Temp`) drops below `min_inlet_temp`, or when the unit has been off for
`max_off_hours` at `cold_outdoor` or below.

Commands are sent on change and re-sent (at most every 5 minutes) if HeishaMon reports a
different value, e.g. after a lost command or a change on the panel. The outlet target is only
sent in direct (fixed outlet) heating mode.

## MQTT

| Direction | Topic | |
| --- | --- | --- |
| in | `spotprice/SE3/schedule` | price schedule from `spotprice-mqtt` |
| in | `outdoor/temperature_1h` | outdoor temperature from the `outdoor` service |
| in | `sensors/T/esp32/2/<address>` | one-wire tank layer and pipe temperatures (`[tank]` in the config) |
| in | `panasonic_heat_pump/main/{Heatpump_State, Z1_Heat_Request_Temp, Main_Inlet_Temp, Main_Outlet_Temp, Outside_Temp, Heating_Mode, Operating_Mode_State, Pump_Flow, Compressor_Freq}` | heat pump state |
| in | `hpadvisor/charge/boost` | publish anything (not retained) to run now, ignoring price |
| out | `panasonic_heat_pump/commands/SetHeatpump`, `.../SetZ1HeatRequestTemperature` | only when not in dry-run |
| out | `hpadvisor/charge/state` | retained JSON: decision, reason, the model's numbers, planned runs |
| out | `hpadvisor/tank/state` | retained JSON: tank layer and pipe temperatures, stored energy |
| out | `hpadvisor/status` | retained `online` / `offline` (last will) |

```json
{"on": false, "reason": "waiting for planned run", "dry_run": true,
 "outdoor": -0.2, "load_kw": 4.64, "radiator_need": 39.6, "return_temp": 33.9,
 "usable_kwh": 8.9, "full_kwh": 12.9, "top": 54.7, "hours_left": 1.9, "unmet": false,
 "runs": [{"start": "2026-12-29T20:45+01:00", "end": "2026-12-30T01:45+01:00", "avg_price": 149.2}, …],
 "hp_heat_kw": 9.0, "load_kw_per_k": 0.19,
 "learned": {"hp_heat_kw": null, "hp_hours": 0.0, "load_kw_per_k": null, "load_hours": 0.0}}
```

## Running

```sh
cp hpadvisor/hpadvisor.example.toml hpadvisor.toml     # edit to taste
MQTT_HOST=broker.lan uv run hpadvisor --config hpadvisor.toml          # dry run
MQTT_HOST=broker.lan uv run hpadvisor --config hpadvisor.toml --no-dry-run
mosquitto_sub -h broker.lan -t 'hpadvisor/#' -v
mosquitto_pub -h broker.lan -t hpadvisor/charge/boost -m 1             # run now
```

Watch `hpadvisor/charge/state` and the `DRY RUN: would publish` log lines for a while before
going live.

**Before going live**, check that:

- the heat pump is in heat mode with direct (fixed outlet) heating control
  (`Heating_Mode` 1) and the DHW function off, as it is now;
- a Home Assistant automation switches the heat pump on when `hpadvisor/status` goes `offline`.

## Tuning

Most numbers in `[charge]` are first guesses. The output and the demand are learned (see
above); for the rest, the tank and heat pump sensors are in Home Assistant's long-term
statistics:

- `radiator_curve`: the radiator supply temperature (`radiator_supply`) the shunt settles on
  at different outdoor temperatures.
- `dhw_cooling_rate`: the top layer's fall while off (0.1 K/h without showers on 2026-12-29).
- `restart_below`: lower means fewer, longer runs; higher keeps more heat in reserve.
- `balance_temp`: the outdoor temperature where the house needs no heat.
