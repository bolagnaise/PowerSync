<!-- release: v2.12.2224 -->

## Sleeping Teslas at home are recognised after a restart

After a Home Assistant restart, a sleeping Tesla doesn't report its location until it wakes. PowerSync treated it as away, so automatic charging could skip a car that was plugged in at home.

PowerSync now counts the car as home when your Wall Connector is currently connected and reports that car's VIN.

- This works for Tesla Powerwall sites where Tesla lists the Wall Connector with the Powerwall.
- It needs a reading from the last 5 minutes and an exact VIN match. An old VIN left on the connector doesn't count.
- If the car reports its own location, PowerSync still uses that first.

Install the update and restart Home Assistant. There is nothing to turn on.
