# Acc. tank is the core of the system

Tank volume is 750 l. Radiators are supplied via a 4-way schunt controlled by
"computer" in the original pellet burner, that mostly is dormant due to
maintenance and high pellets price. The schunt mixes 1) rad. return, 2) low
level tank connection and 3) above mid level tank connection (guess is ~70%
from tank floor).

The primary heat source to tank is the Aquarea heat pump that circulates water
all the way to the outside pump. Note freezing risk, so some flow in the HP
circuit should be maintained when cold weather.

Heated water from Aquarea is injected at ~65 % tank height through a low impulse
nozzle I've designed. It retains tank stratification pretty well.

The Aquarea has no temperature information from the tank itself presently. It
only knows the return flow value, which may cool significantly and differ from
tank between runs. However, I think this return flow temperature is what the 
HP believes is the tank temp. This is the present setup. Heishamon will instead
read tank sensors (see hpadvisor/README-tank-sensors.md) and energy price
(spotprice/README.md) and control the Aquarea HP.
