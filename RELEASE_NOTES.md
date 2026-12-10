<!-- release: v2.12.2068 -->

## New Powerwall Phase Readings diagnostic sensor

Three-phase Powerwall sites get a new **Phase Readings** sensor on the Powerwall device. It shows what the Tesla gateway measures on each phase: power, current and voltage from its CT clamps, plus the phase each Powerwall has detected it is on.

Comparing it with your own per-phase meter helps spot a CT clamp on the wrong phase or fitted backwards. The readings come from the battery health check PowerSync already runs every few minutes, so no new commands are sent to the gateway. Serial numbers are shortened to their last four characters.

Update through HACS and restart Home Assistant.
