<!-- release: v2.12.1942 -->

## Powerwall local discharge no longer stops after one incomplete gateway reading

With local battery control, PowerSync renews an optimiser discharge every 10 seconds using a fresh reading from the Powerwall gateway. When the gateway briefly left out a value such as battery power, PowerSync stopped the discharge. The battery then went back to normal operation, often charging from solar, until the optimiser's next 5-minute check, and the dashboard showed a planned export the battery wasn't doing.

PowerSync now keeps the accepted command running and reads the gateway again a few seconds later. It never sends a power request from an incomplete reading. A second incomplete reading in a row, an off-grid reading, low battery or a network export limit still stops the discharge as before. The Home Assistant log now also states why a local discharge stopped.

Applies to paired Powerwalls using local battery control. Update through HACS and restart Home Assistant.
