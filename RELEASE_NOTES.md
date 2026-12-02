<!-- release: v2.12.1947 -->

## Generic chargers: no repeated "EV stop needs attention" after a Quick EV charge

When a Quick EV charge ends, PowerSync turns the charger off. Some cloud chargers, including the GoodWe SEMS wallbox, can't confirm a stop while they're idle. If the car had already been unplugged, PowerSync kept retrying that stop and showed **PowerSync: EV stop needs attention** after every Home Assistant restart.

PowerSync now treats the Quick EV charge as finished when the charger switch is off, the connector status sensor reports no car (for example `not_plugged_in`), and the charger power sensor, if you've set one, reads 0. In that case it doesn't send the stop again and clears any earlier warning for that charger. If the car is still connected, or a reading is missing or out of date, PowerSync still sends the stop and warns you if it can't confirm it.

Update through HACS and restart Home Assistant. If a leftover Quick EV stop is still pending, that restart finishes it without another stop, as long as the charger reads off with no car plugged in.
