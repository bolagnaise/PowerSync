<!-- release: v2.12.2126 -->

## No false "EV stop needs attention" alert when a schedule restarts the car

When Scheduled Charging (or another PowerSync mode) restarted a Tesla some time after PowerSync had stopped it, the car could start charging a few seconds before the restart finished. PowerSync then read that charge as the earlier stop failing and raised "Vehicle telemetry still reports charging at least 90 seconds after the stop request".

PowerSync now ignores its own restart when checking an earlier stop, so the alert only appears when a stop genuinely did not take effect. This changes only the warning; it does not change when charging starts or stops. Update through HACS and restart Home Assistant.
