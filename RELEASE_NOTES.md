<!-- release: v2.12.1905 -->

## Dashboard no longer says "Charging" while the battery discharges

When the optimiser planned a charge but no charge command was active, the **Right now** card could say "Charging from solar." even while the battery was discharging or idle. This happened, for example, while a Powerwall ran its own calibration and exported to the grid. The headline now shows what the battery is actually doing, and the card adds "The plan is to charge now, but the battery is not charging." Real charging and active charge commands keep their usual wording.

## Tesla charging works again after changing the control method

If you switched your Tesla control method (for example from Both back to Fleet API only), PowerSync could keep refusing to start your car's charging, change its current or stop it. Solar Surplus stayed on "waiting for fresh charging-state confirmation" and current changes were never sent.

PowerSync now releases the old Fleet API or Teslemetry connection automatically on the next charging command. It does this when the same vehicle entities are still installed and no earlier command, Boost or timed charge is still waiting to finish. Nothing needs to be done after updating.

Update through HACS and restart Home Assistant.
