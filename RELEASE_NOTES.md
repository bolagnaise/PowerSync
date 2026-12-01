<!-- release: v2.12.1924 -->

## GoodWe: battery exports keep your inverter's own export limit

Before every scheduled or manual battery export (force discharge), PowerSync switched off the GoodWe export limiter in case its own zero-export curtailment was still applied. It did this even when solar curtailment was off and PowerSync had never set a limit. An export limit set on the inverter itself, for example by your installer, was turned off and not put back. If the inverter didn't confirm that change straight away, the export also failed with a curtailment error in the log.

PowerSync now releases only limits it set itself, plus a 0 W zero-export hold that would block the export. Any other limit stays as it is, and battery exports run within it.

If your inverter has an export limit that earlier versions may have switched off during a battery export, check it in your GoodWe app. Update through HACS and restart Home Assistant.
