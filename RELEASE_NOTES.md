<!-- release: v2.12.1940 -->

## Smart Schedule no longer stops a car that has just been plugged in

If you plugged in between two optimizer runs while the car was charging, Smart Schedule's solar session could stop it about 30 seconds after starting, because the earlier run had marked the car as unplugged for that 5-minute slot. That gate no longer stops a car that is charging; it can still hold off a start until the next run.

## Every PowerSync EV stop is logged with its reason

Each stop PowerSync sends now appears in the Home Assistant log as an EV decision line with its reason (for example "optimizer planned 0 kW for this slot"), even with default logging. Smart Schedule also reports a solar session that is holding the car at 0 A as waiting instead of charging.

Update through HACS and restart Home Assistant.
