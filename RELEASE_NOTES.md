<!-- release: v2.12.2107 -->

## Smart Optimization can be turned back on after a withheld reload

When PowerSync reloads (for example after turning Monitoring Mode on or off) while a battery command is still being restored, Home Assistant can hold the reload back ("Native Max cleanup is pending; integration unload was withheld"). PowerSync had already disconnected the optimiser and marked Powerwall control as stopping by then. The integration stayed running but left in that state: the optimiser stopped planning, turning Smart Optimization back on failed with "HA optimiser access is required", and Monitoring Mode restore kept retrying until Home Assistant restarted. A withheld reload now reconnects the optimiser and restarts the Powerwall and Tesla EV recovery workers it had stopped, so PowerSync keeps working without a restart.

Update through HACS and restart Home Assistant.
