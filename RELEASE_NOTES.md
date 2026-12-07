<!-- release: v2.12.2012 -->
## Sungrow solar curtailment rechecks the export limit

On a Sungrow battery system, PowerSync could show solar curtailment as active while the inverter still allowed export at a higher limit. Excess solar could then go to the grid while you were being charged to export it.

PowerSync now checks the limit reported by the inverter during curtailment. If it's too high or turned off, PowerSync sets it again. A planned battery export also no longer leaves its own higher limit in place when it ends.

Update through HACS and restart Home Assistant.
