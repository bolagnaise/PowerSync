<!-- release: v2.12.2195 -->

## Price Level no longer stops a charge that Scheduled Charging allows

If a car started charging by itself inside your Scheduled window, Price Level could stop it, for example because the home battery was below Price Level's minimum. This could happen right after a manual Force Charge ended, because PowerSync doesn't manage EV charging while one is running.

Price Level now leaves that charge alone while Scheduled Charging allows charging at the current time and price, and Scheduled takes it over. Price Level still stops it during a demand window that blocks grid charging, or if the car's external session policy is set to abort.

## Tesla Bluetooth bridges: control during a steady charge

Some Tesla Bluetooth bridges send a reading only when it changes. While a car charged at a steady rate, PowerSync treated those readings as out of date. It then held back charging-rate changes, sent Stop late, and kept logging **Failed to set amps** every five minutes.

PowerSync now uses other values from the car that keep changing during a charge, such as voltage and energy added, to confirm that the bridge is still in contact with it. It also no longer resends a charging rate the car is already using. This applies to bridges without PowerSync's own timestamp sensors, such as the multi-car ESPHome firmware.

Update through HACS and restart Home Assistant.
