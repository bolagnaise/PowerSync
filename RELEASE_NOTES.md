<!-- release: v2.12.1905 -->

## Dashboard no longer says "Charging" while the battery discharges

When the optimiser planned a charge but no charge command was active, the **Right now** card could say "Charging from solar." even while the battery was discharging or idle. This happened, for example, while a Powerwall ran its own calibration and exported to the grid. The headline now shows what the battery is actually doing, and the card adds "The plan is to charge now, but the battery is not charging." Real charging and active charge commands keep their usual wording.

Update through HACS and restart Home Assistant.
