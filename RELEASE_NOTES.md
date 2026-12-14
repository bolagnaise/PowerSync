<!-- release: v2.12.2103 -->

## Block battery export now stops automation force discharges

**Block battery export** already stopped optimiser exports, Amber SmartShift automatic discharge and AEMO spike exports. A PowerSync automation with a **Force discharge** action still ran and exported stored battery energy while the switch was on.

While **Block battery export** is on, an automation's Force discharge action is now skipped. It isn't reported as a failed action. Turning the switch on also ends a force discharge that an automation has already started. A force discharge you start yourself still runs.

Update through HACS and restart Home Assistant.
