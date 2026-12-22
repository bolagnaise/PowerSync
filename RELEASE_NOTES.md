<!-- release: v2.12.2184 -->

## Blocking exports or grid charging now acts straight away

Turning on **Block Battery Export** while the optimiser is exporting now tells the battery to stop straight away. Before this, the setting saved, but the export could keep running for several minutes while PowerSync finished working out a new plan.

Turning off the optimiser's **grid charging** setting does the same for a grid charge the optimiser started.

Other optimiser setting changes also take effect sooner, because PowerSync drops a half-finished plan that used the old setting and starts again.

Your battery still needs a little time to wind down after the stop command, about 90 seconds on a Powerwall. A force charge or discharge you started yourself is left alone.

This has been checked with automated tests, but not yet on a live battery.

Update through HACS and restart Home Assistant.
