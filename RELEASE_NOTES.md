<!-- release: v2.12.2217 -->

## Car charging pauses during a grid outage (Powerwall)

If the grid goes down, PowerSync no longer lets a schedule drain your Powerwall into the car. While the Powerwall is off-grid, Scheduled, Price Level and Smart Schedule don't start or wake a car, and PowerSync stops a charge they are running. Charging can resume once the Powerwall reports that the grid is back.

This is on by default. To turn it off, open the PowerSync options in Home Assistant, go to EV charging, and switch off Pause automatic car charging during a grid outage.

It doesn't stop manual charging, Solar Surplus, or a charge the car starts from its own schedule. For those, set Off-Grid EV Reserve (Vehicle Charging During Power Outage in the Tesla app) to the battery level you want to keep for your home. PowerSync's own off-grid solar curtailment works as before.

## Stop keeps a car stopped, and slow starts can finish

- After you press Stop, Smart Schedule leaves the car alone for 15 minutes, whatever power source it planned. A start or Boost you press yourself still works straight away.
- A start that takes a long time, for example when it replaces a charge already running, now finishes in the background instead of being cancelled halfway.

Update through HACS and restart Home Assistant.
