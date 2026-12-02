<!-- release: v2.12.1933 -->

## EV Battery Level now shows the plugged-in Tesla on Bluetooth bridges

With the EV provider set to Tesla BLE and cars mapped to their bridges by VIN, a Tesla Wall Connector that reported the plugged-in car showed up as a separate "Wall Connector" entry with no battery level. EV Battery Level could then stay unknown and the dashboard showed --% next to the Wall Connector, even though the car's bridge had a reading. PowerSync now uses the Tesla BLE vehicle mapping to match the Wall Connector to that car's bridge, so the sensor and dashboard show its battery level and charging power as one entry.

If the Wall Connector does not report which car is plugged in, or the car is not in the mapping, PowerSync still shows it as a separate entry rather than guess.

Update through HACS and restart Home Assistant.
