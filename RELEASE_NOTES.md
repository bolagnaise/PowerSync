<!-- release: v2.12.2148 -->

## Starting EV charging from a Wall Connector row checks the right car

When the EV Charging card showed your car as a separate "Wall Connector" loadpoint, Solar Only and the other start buttons could check the wrong car's location. With two Teslas, a start could fail with "Vehicle is not at home" just because the other car had left.

PowerSync now uses the vehicle the Wall Connector reports as connected for that loadpoint, for the home and plug checks and the start command. Update through HACS and restart Home Assistant.
