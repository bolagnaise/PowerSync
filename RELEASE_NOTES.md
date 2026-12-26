<!-- release: v2.12.2216 -->

## Stop a Tesla at its Sigenergy charger when the car can't be reached

If PowerSync loses its connection to your Tesla, for example because Bluetooth is down, it can't tell the car to stop charging. A new setting lets it stop the Sigenergy AC charger (EVAC) instead.

PowerSync uses this only when every connection you have set up to the car is down, the charger shows a car charging, and PowerSync wants it stopped. It turns the charger back on when it next starts the car. It doesn't start or slow the car through the charger. If you want to charge another way after a backup stop, start the charger in the Sigenergy app.

The setting is off by default. To use it, open the PowerSync options in Home Assistant, go to EV Charging, then Sigenergy EV charger, and turn on Stop the Tesla at this charger when it can't be reached. Check the charger's host, port and slave ID there too. You can leave Enable Sigenergy EV charger off.

It works with one Tesla on an EVAC. Leave it off if another car ever uses the charger, because PowerSync can't tell which car is plugged in.

## Smart Schedule plans that must reach their target

- When solar hours alone can't reach the target in time, the plan now adds grid charging to those hours.
- On a circuit shared between chargers, the plan finishes about 25 minutes early when the hours allow it.
- The car and home battery plans no longer keep reversing each other.

## Clearer off-grid EV reserve wording

The Tesla off-grid EV reserve is now described as the battery level kept for your home.

Update through HACS and restart Home Assistant.
