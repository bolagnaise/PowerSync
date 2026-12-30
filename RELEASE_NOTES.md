<!-- release: v2.12.2255 -->

## Powerwall: no 5-minute charging break while a car charges on a schedule

This affects Powerwalls charging from the grid through **Local V1R**, including when **Automatic** picks it, while a scheduled car charge is holding the home battery.

A new plan sometimes left out a single 5-minute slot, then went straight back to charging at the same price. PowerSync stopped the Powerwall for that slot, which saved nothing. The Powerwall now keeps charging through a gap like that, as it already did with Tariff control.

It still stops if the next slot doesn't charge, if the skipped slot costs more, or if the plan gives that slot to the car. Your grid import limit still applies.

Update through HACS and restart Home Assistant. There are no settings to change.
