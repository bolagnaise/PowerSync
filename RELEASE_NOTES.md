<!-- release: v2.12.2259 -->

## Tesla: a 1% reserve is now held at 1%, not 100%

When the optimiser paused a Powerwall that was at 1% charge, PowerSync set the backup reserve to 1% and then to 100%. A 100% reserve tells the Powerwall to charge, including from the grid. The next plan update put the reserve back, so it could look like force charging switching on and off every few minutes.

PowerSync now keeps the reserve at 1% in that case. The same correction applies when it restores a 1% reserve after a temporary change.

This applies to Tesla Powerwall. Update through HACS and restart Home Assistant. There are no settings to change.
