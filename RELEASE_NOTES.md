<!-- release: v2.12.2274 -->

## Tesla BLE: one car is no longer controlled as two

This affects setups that use **Tesla BLE** as the only EV provider, with a car whose charging settings are saved under its VIN.

Solar Surplus controlled the car under its VIN while Scheduled Charging controlled it under the bridge's name, such as `ble_tesla_ble`. Neither could see the other, so the car could appear twice on the dashboard and one mode could stop a charge the other had just started.

PowerSync now treats both names as the same car. Scheduled Charging can take over from Solar Surplus during its window, and Solar Surplus can use the car outside it. The settings saved under the VIN, such as amps, now apply to both modes.

Nothing needs to be deleted. If you have more than one bridge, or more than one saved VIN, enter your Tesla BLE vehicle mapping so PowerSync knows which car is which.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real car.
