<!-- release: v2.12.2202 -->

## Tesla charging recovers on Bluetooth bridges that only report changes

Some multi-car Tesla Bluetooth bridges send a reading only when it changes. If PowerSync lost the reply to one Start or Stop, it could hold that car indefinitely. Solar charging then never started, and Home Load could stay unknown.

- PowerSync now releases the car once the bridge shows it stopped, or charging, and later readings from the same car confirm it. This needs at least three minutes after the command, and can take longer on a car whose readings are not changing.
- Starting a car that is already awake but idle no longer fails because Wake timed out. Expect the Wake step to take about 80 seconds on these bridges.

This applies to bridges with a Present sensor for each car and no Bluetooth connection sensor. Other bridges are unchanged. No settings need changing.

Update through HACS and restart Home Assistant.
