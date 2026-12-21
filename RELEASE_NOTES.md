<!-- release: v2.12.2174 -->

## Powerwall stays on hold during idle periods while a car charges

- When PowerSync held a Powerwall at 0 W for a planned idle period and an EV charging mode then asked to preserve the home battery, it swapped that hold for a backup-reserve hold. With the battery at 80% or below, the swap could take about 30 seconds, and the Powerwall supplied the car in the meantime. If the request kept switching on and off, this repeated every minute.
- PowerSync now keeps the 0 W hold in place, because it already stops the battery discharging. If the hold can't be renewed, PowerSync still switches to the backup-reserve hold.

This applies to Powerwalls paired for local control. Other batteries and control methods are unchanged.

## Clearer message when a support invitation is refused

If the support service refuses an invitation, the reason now appears beside Get pairing code.

Update through HACS and restart Home Assistant.
