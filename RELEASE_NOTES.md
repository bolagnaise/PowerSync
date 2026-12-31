<!-- release: v2.12.2257 -->

## Optimiser plan: see past car charging

The **Car charging** row on the **Optimiser plan** card only showed planned charging. It now also shows when your car charged over the last 12 hours, faded like the battery row above it. Touch or hover over a past time to see the average charging power.

Past charging comes from the **EV Power** sensor's Home Assistant history, so charging from before this update can show too. That sensor follows one car at a time, so if two cars charged together the row shows one car's power.

The times under the graph also no longer run into each other on a phone.

Update through HACS and restart Home Assistant. There are no settings to change.
