<!-- release: v2.12.1883 -->

## Changing the battery goal no longer stops a Powerwall grid charge

Switching the battery goal between Standard, Cost Neutral and Profit Max while the optimiser was force-charging a Powerwall through the local gateway briefly restored normal operation. Charging stopped for a minute or two until the new plan started it again. An active charge now keeps running while the optimiser replans, and the new plan decides whether it continues.

This affects Tesla Powerwall systems that use local gateway control. Update through HACS and restart Home Assistant.
