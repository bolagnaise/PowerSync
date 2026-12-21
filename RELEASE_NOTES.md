<!-- release: v2.12.2165 -->

## Tesla cars use their BLE bridge first

If a Tesla has a BLE bridge mapped to it and the EV provider is set to Both, PowerSync now always tries the bridge first. Before, a car could stay stuck on the Teslemetry/Fleet route after one earlier cloud command (for example a charge-limit sync while the car slept). When the Teslemetry account ran out of command credits, every start, charge-rate change and wake failed, even though the bridge was connected.

- Start, charge rate and charge limit go over BLE whenever the bridge is available. The cloud is only a fallback when a BLE command fails.
- Waking the car for a command goes over BLE before any cloud wake.
- Fresh BLE readings (battery level, charge limit, plugged in, charging state and power) take priority over newer cloud readings. The cloud only fills a reading BLE doesn't have.

## Overnight update failures stay visible

The "PowerSync couldn't update itself overnight" notice in Repairs no longer clears itself when Home Assistant can't find the update entity.

Update through HACS and restart Home Assistant.
