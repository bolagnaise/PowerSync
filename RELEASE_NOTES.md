<!-- release: v2.12.1943 -->

## Controlled Calibration drains to its target with Auto-Apply and Cost Neutral

Controlled Calibration now drains your Powerwall to its 10% target when Auto-Apply reserve or Cost Neutral is on.

With Auto-Apply on, the optimiser already solved against the calibration's 10% target. But the applied reserve on the Optimisation Settings screen and the "Active software export floor" on the strategy card kept showing the auto-applied value. These now show the calibration target while the drain runs, then return to the auto-applied reserve. The setting you can edit stays at your normal value.

With Cost Neutral on, its daily earnings cap blocked the export that drains the battery, so the calibration stalled. Cost Neutral now pauses while a calibration drain is planned and resumes once the battery is drained, through refill and normal operation. The calibration status shows `cost_neutral_paused`, and Cost Neutral's status reports that it is paused for Controlled Calibration.

Update through HACS and restart Home Assistant.
