<!-- release: v2.12.1964 -->

## Controlled Calibration: one cycle per Tesla calibration request

Tesla takes over a Powerwall once per calibration request. After that, the gateway can keep **CalibrationRequested** raised for days while following every PowerSync command. Full drains and hours held at 100% don't clear it. Controlled Calibration used to run another full drain-and-refill a day after its first cycle. That cycle couldn't clear the request, so the drain was wasted.

Each request now gets at most one controlled cycle. No cycle starts if Tesla has already run its own calibration for the request. The switch's attributes show a lingering request with the reason `request_lingering_after_tesla_calibration` or `request_lingering_after_cycle`, and the optimizer plans normally. Turning the switch off and on doesn't start another cycle for the same request. A new request, raised after the old one clears, gets its own cycle.

PowerSync still watches for a Tesla takeover while the request is raised. It pauses control or stops forcing export only when the battery is seen acting against PowerSync's command.

Update through HACS and restart Home Assistant.
