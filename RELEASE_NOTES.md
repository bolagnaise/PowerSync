<!-- release: v2.12.2196 -->

## Powerwall no longer drops to its normal reserve when a grid charge ends while a car is charging

With Preserve home battery active, the end of an optimizer grid charge briefly put the backup reserve back to its normal value before raising it again. The Powerwall could feed the car during that gap. PowerSync now raises the reserve first and keeps it there until the car no longer needs the battery held.

This covers grid charges that the optimizer ends itself, with the battery at 80% or below. Charges using Tesla's native maximum charge rate still work as before.

## Home Assistant log errors

- Fixed "Event is not JSON serializable" for `power_sync.set_self_consumption`, and the websocket error logged with it. Hold SoC had the same problem.
- Fixed the `device_registry.devices` deprecation warning, which would have become an error in Home Assistant 2027.9.

Update through HACS and restart Home Assistant.
