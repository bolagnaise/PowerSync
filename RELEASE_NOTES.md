<!-- release: v2.12.2112 -->

## A leftover force tariff no longer blocks the restore after a snapshot restore

v2.12.2111 taught PowerSync to replace a force tariff left on the Powerwall by an earlier PowerSync session (for example `DISCHARGE_10`). One case was still missed: if PowerSync had already tried to put back the tariff it saved before forcing (for example while Monitoring Mode was on) and Tesla never confirmed it, the restore kept waiting on the leftover force tariff without sending anything, and battery control stayed held.

PowerSync now replaces its own leftover force tariff with your live Amber tariff in that case too. Tariffs that PowerSync did not create still stop the restore rather than being overwritten. Monitoring Mode must be off for the restore to run.

Update through HACS and restart Home Assistant.
