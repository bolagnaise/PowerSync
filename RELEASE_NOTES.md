<!-- release: v2.12.1944 -->

## Controlled Calibration completes in Standard and Profit Max

Controlled Calibration now completes its drain and refill under both the Standard and Profit Max battery goals.

In Standard, the optimiser won't sell stored battery energy below what it cost. That rule could stop the calibration drain partway, around 40% instead of the 10% target. During a planned calibration drain the battery may now export down to the target even at a small loss. Outside a calibration nothing changes.

In Profit Max, holds that keep the battery from charging so solar can be exported could land in the calibration refill window and leave the battery far short of full. Those holds are now released between the end of the drain and the refill, so solar charges the battery instead. The calibration status shows how many were released (`profit_max_holds_released`).

Update through HACS and restart Home Assistant.
