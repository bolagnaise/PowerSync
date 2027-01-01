<!-- release: v2.12.2262 -->

## GoodWe: solar curtailment now works for a separate Modbus TCP inverter

This affects you only if a GoodWe inverter is set up as your separate AC-coupled inverter over Modbus TCP. GoodWe hybrid battery systems and the GoodWe Experimental entities use different controls and are not affected.

PowerSync was writing to the inverter's eco mode schedule instead of its export limit. Export was not limited, even though PowerSync reported that it was, and the first eco mode schedule was switched off.

PowerSync now sets the export limit to 0 W and reads it back to confirm. Afterwards it puts your previous limit back, including after a Home Assistant restart. An export limit that PowerSync did not set is left alone.

**Check this if you are affected:** look at the first eco mode schedule in GoodWe's app and set it again if you use it. PowerSync cannot recover the old values.

ES and EM models do not offer this limit over Modbus TCP, so PowerSync no longer tries to curtail them this way.

The registers were checked against GoodWe's known register map, but this has not yet been tested on a real inverter. If you have one, please tell us on Discord how it goes.

Update through HACS and restart Home Assistant when no curtailment or force charge or discharge is running.
