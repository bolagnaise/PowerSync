<!-- release: v2.12.2221 -->

## Option to stop all car charging during a grid outage (Powerwall)

The outage pause added in v2.12.2217 only covers charging that PowerSync's Scheduled, Price Level and Smart Schedule modes start. A new option covers the rest.

With **Stop all car charging during a grid outage** on, PowerSync stops any car it sees charging at home while the Powerwall is off-grid, whoever started it: Solar Surplus, Boost, a manual start or the car's own schedule. It tries again if the car keeps charging, and refuses new starts from PowerSync until the grid is back.

It is **off by default**. To turn it on, open the PowerSync options in Home Assistant, go to **EV charging**, and switch it on.

- PowerSync can only stop a car or charger it is set up to control, and it needs a current charging status or power reading to see a charge it didn't start.
- If your internet goes down with the grid, cloud control of the car may not work. Local Bluetooth control still can.
- A car you handed over to Tesla's own Charge on Solar is not stopped.
- PowerSync's automatic modes can charge again once the grid returns. It doesn't restart a charge that you or the car started.

Update through HACS and restart Home Assistant.
