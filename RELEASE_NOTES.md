<!-- release: v2.12.2048 -->

## Smart Schedule no longer stops a car that is charging to plan

Smart Schedule could cut a charging car to 0 A even with plenty of solar and grid power available. It compared the car's planned rate with the charging power of the whole site. That figure could include another car, or count the same car twice when both the car and a Sigenergy AC charger report it.

PowerSync now compares the plan with that car's own charge rate. Your grid import limit still applies. Update through HACS and restart Home Assistant.
