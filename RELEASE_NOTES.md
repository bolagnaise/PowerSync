<!-- release: v2.12.2151 -->

## Tesla BLE: Wall Connector starts reach the right car with several BLE cars

With the Tesla BLE (ESPHome) control method and more than one BLE car, a charge started from the Wall Connector row was accepted but never reached the car. The log showed "Refusing ambiguous Tesla BLE command" even when the Tesla VIN to BLE bridge mapping already named the car's prefix.

PowerSync now sends the command to the BLE car that the mapping assigns to the Wall Connector's VIN. A VIN with no mapping entry is still refused rather than guessed. Update through HACS and restart Home Assistant.
