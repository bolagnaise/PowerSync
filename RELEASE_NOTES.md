<!-- release: v2.12.2218 -->

## Finds hidden solar for your car in minutes (Tesla Powerwall)

If you use **Raise the car's rate while export is blocked**, PowerSync now tries the car at its highest allowed rate first, then drops it to what your solar can cover. In our simulations this settled within a few minutes. Climbing 1 A at a time took 20 minutes or more, which could use up the last hours of sun.

- If the first drop goes too far, PowerSync raises the rate again in small, growing steps.
- After a shortfall, it still waits 20 minutes before trying the highest rate again.
- Each trial can draw several kW from the Powerwall or grid, usually for a minute or two. To limit that, lower the car's maximum charging amps.

The setting is still off by default. It works when the export rule is **never** and the Powerwall is at least 99%, and you'll find it under Automatic solar charging on the PowerSync dashboard. Charger, shared-circuit and Smart Schedule limits still apply.

Update through HACS and restart Home Assistant.
