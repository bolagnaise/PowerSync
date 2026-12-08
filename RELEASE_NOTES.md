<!-- release: v2.12.2030 -->

## Tesla battery level missing from the energy flow card

If your Tesla's Home Assistant entities don't include the car's name (for example `sensor.battery_level`), the energy flow card and the app could show 0% or no battery level for the car. PowerSync now reads the battery level, charging state and online status from these entities.

Update through HACS and restart Home Assistant.
