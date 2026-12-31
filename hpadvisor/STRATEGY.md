# The strategy behind the heat pump advisor

The heat pump charges a 750 l tank, and the tank heats the house. Electricity prices change every
quarter of an hour, but the house doesn't care when its heat was made. So the advisor makes heat
when it is cheap, lives on the tank when it is dear, and keeps the runs few and long.

This page explains the idea. Settings, topics and how to run it are in [README.md](README.md).

## The tank empties from below

Hot water stays on top. The radiators draw at about 130 cm and send their cold return in at the
bottom, so a boundary, the *front*, rises through the tank as heat is used. Above it the water
is still hot; below it is useless to the radiators.

![Three tanks. The front between hot and cold water starts at the bottom, passes 30 cm, and finally reaches the radiators' draw point](docs/tank.svg)

This is why the heat pump is switched **off completely** between charges. If it only idles, its
circulation pump keeps stirring the tank, and the sharp front turns into lukewarm water.

The recordings show the front clearly. Each sensor stays hot until the front arrives, then falls
by 15–20 °C within an hour:

![Tank temperatures on 30 December. After the charge ends at 14:30, the sensors at 30, 95 and 130 cm fall one after the other, while the top stays hot](docs/front.svg)

## How much heat is left?

The heat left is the hot water between the front and the draw point. But four sensors only see
the front when it passes them. In between, the advisor works out where it must be from how much
heat the house uses, and corrects itself at each sensor. It also learns how fast the front
really moves compared with the calculation.

Two more numbers are measured all the time: what the heat pump delivers, and what the house uses
per degree of cold outside.

## When to charge?

Every minute the advisor looks for the cheapest schedule for the next 24 hours. It weighs:

| | What it does to the plan |
|---|---|
| Electricity price, quarter by quarter | moves charges to cheap hours |
| A cost for every start (2 kr) | fewer, longer runs: less wear, more calm |
| A fuller tank costs a little more to heat | doesn't fill it just because it can |
| Too cold radiators or hot water | so expensive that it's avoided whenever possible |
| Heat left at the end of the 24 hours | worth something, so the plan doesn't end on empty |

![Price and usable heat for 24 hours. Four charges are planned: a short one at 18:15, and longer ones at 22:00, 03:45 and 10:00](docs/plan.svg)

This plan shows the thinking. The tank runs out at 18:15, in the dearest hours, so the advisor
charges only as much as it needs to reach the cheaper evening. It then fills up before midnight
and again before the price rises at 06:00.

Only the first step of the plan is carried out. A minute later there is a new plan, based on what
the tank, the weather and the prices look like by then.

```mermaid
flowchart LR
    S[Tank sensors] --> H[Heat left]
    O[Outdoor temperature] --> N[What the house needs]
    H --> P[Cheapest plan, 24 h]
    N --> P
    E[Prices] --> P
    P --> D{On now?}
    D --> HP[Heat pump on or off]
    HP -->|every minute| S
```

## How much can it save?

The tank holds roughly three to four hours of heat at around 0 °C. That is the limit: the
advisor can move a charge by a few hours, not from one day to the next. What it saves therefore
depends on how much the price varies **within a few hours**, not on how high it is.

Simulated with the prices of 30–31 December 2026, against two simple rules (start when the
radiator layer gets cold, stop when the tank is full):

| | Simple rules | Advisor | Saving |
|---|---|---|---|
| Prices as they were | 59 kr/day | 54 kr/day | 8 % |
| Twice the price swings | 59 kr/day | 51 kr/day | 14 % |
| 8 °C colder | 78 kr/day | 74 kr/day | 5 % |

The number of starts was about the same (6–8 a day). Prices were unusually low and even that week,
so larger savings are plausible in a normal winter week. In cold weather the tank empties faster,
which leaves less room to choose.

These numbers come from a simplified model of the tank, without defrosts. They show the
direction; the comparison with real charges remains to be done.

## When something goes wrong

The safe state is **on**: the heat pump then looks after itself with its own thermostat.

- A tank sensor is missing: the heat pump is left on.
- The advisor is stopped: it switches the heat pump on first.
- The advisor crashes: it shows as `offline` on MQTT, and Home Assistant should switch the heat
  pump on. That automation must be in place before going live.

The compressor is *not* used to tell whether the heat pump is running, because it also stops
during every defrost.

**Status:** dry run. The advisor says what it would do, while two simple Home Assistant automations
control the heat pump.
