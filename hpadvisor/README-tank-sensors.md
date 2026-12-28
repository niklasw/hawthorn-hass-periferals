# Temperature sensors on and close to acc. tank

Eight (8) W1 DS18B20 sensors connected to one ESP32 measures temperature in/on
the tank, radiator supply and return and Aquarea supply and return (tank-side,
~10 m pipe length from the HP.

Note that the sensors (or ESP) occationally misses a measurement and a negative
120 (I think) temperature is resulting. These must be filtered.

## On tank

Measured from floor. Topic on MQTT bus and Hass mqtt.sensor id

-  30 cm. Thermowell. ~7 cm above the HP and(!) radiator return line
    - state_topic: "sensors/T/esp32/2/28:37:94:8C:54:22:08:62"
    - unique_id: sensor.temperature.acc_tank_1
-  95 cm. Thermowell.
    - state_topic: "sensors/T/esp32/2/28:F6:A0:92:54:22:09:22"
    - unique_id: sensor.temperature.acc_tank_2
- 130 cm. Clamped btw tank insulation and top rad. supply connection.
    - state_topic: "sensors/T/esp32/2/28:FF:64:1F:5B:C5:18:4A"
    - unique_id: sensor.temperature.acc_tank_3
- 161 cm. Thermowell. Same level as top DHW supply connection.
    - "sensors/T/esp32/2/28:FF:64:1F:5B:C6:70:B8"
    - unique_id: sensor.temperature.acc_tank_4

## On pipes

Mounted on pipes, under insulation.

- Radiator supply line
    - state_topic: "sensors/T/esp32/2/28:63:CA:62:54:22:08:FB" 
    - unique_id: sensor.temperature.radiator_line_supply
- Radiator return line
    - state_topic: "sensors/T/esp32/2/28:17:4E:8A:54:22:08:3E"
    - unique_id: sensor.temperature.radiator_line_return
- Heat pump return line (close to tank)
    - state_topic: "sensors/T/esp32/2/28:FF:64:1F:5B:C7:1E:06"
    - unique_id: sensor.temperature.heatpump_line_return
- Heat pump return line (close to tank)
    - state_topic: "sensors/T/esp32/2/28:FF:64:1F:5B:CB:F5:82"
    - unique_id: sensor.temperature.heatpump_line_supply
