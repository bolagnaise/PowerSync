<!-- release: v2.12.1936 -->

## EV Battery Level for Tesla Bluetooth bridges without a status sensor

v2.12.1933 matched a Tesla Wall Connector to the plugged-in car's Bluetooth bridge, but only when the bridge exposes a Status or BLE Status sensor. With bridges that have neither, EV Battery Level stayed unknown and the dashboard showed --% next to the Wall Connector while the car charged. When the Wall Connector reports the plugged-in car's VIN and your Tesla BLE vehicle mapping links that VIN to a bridge, PowerSync now shows that bridge's battery level on the Wall Connector entry.

If the Wall Connector does not report which car is plugged in, or the VIN is not in the mapping, the entry still shows no battery level. Update through HACS and restart Home Assistant.
