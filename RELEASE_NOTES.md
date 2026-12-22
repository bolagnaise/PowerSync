<!-- release: v2.12.2181 -->

## Solar Surplus no longer overshoots after an EV changes speed

After starting or raising a car's charge, PowerSync could combine the car's new charging power with an older solar and grid reading. The spare solar then looked larger than it was, so charging jumped too high, could draw on the home battery, and was then cut back sharply.

PowerSync now waits for a site reading taken after the last change before raising the rate again. Reductions still happen straight away. This applies to Solar Surplus charging and to solar charging under Smart Schedule, and helps most when a Tesla on Bluetooth is paired with Tesla's slower cloud site data.

Update through HACS and restart Home Assistant.
