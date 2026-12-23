<!-- release: v2.12.2188 -->

## Tesla Bluetooth: multi-car bridges are now found

If you use Tesla BLE with the multi-car firmware (esphome-tesla-ble-multi), PowerSync could show battery levels but not find the cars, so Scheduled Charging and Solar Surplus could not control them. PowerSync now finds each car by the firmware's **Present** sensor. You do not need to rename anything.

## Solar Only no longer drops a car because another car is unplugged

With Tesla BLE and two cars, a Solar Only start from the Wall Connector could be accepted and then quietly end, because PowerSync read the other car's plug. Each car now uses only its own bridge.

This needs your Tesla VIN to BLE bridge mapping filled in. Charging settings saved for a mapped car while you used Fleet API now carry over to its bridge.

## Clearer messages when no car can be controlled

- Scheduled Charging no longer logs "Stopped" when it could not tell which car to stop. It now warns that no Stop was sent.
- If Solar Surplus is on but no Tesla has saved charging settings, PowerSync logs one warning.

After updating, Scheduled Charging can stop a Bluetooth car that is charging outside its schedule, where before it could not find the car. Update through HACS and restart Home Assistant.
