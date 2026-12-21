<!-- release: v2.12.2176 -->

## Scheduled Charging no longer switches the battery hold on and off when a car won't start

- With **Keep home battery for the house** on, Scheduled Charging asked for the battery hold just before each attempt to start the car, then dropped it if the start failed. A car that kept failing to start made the hold switch on and off at every retry.
- PowerSync now asks for the hold before the first attempt. After a failed attempt, it asks again only once a start is accepted.
- If the car is charging anyway, for example from a schedule set in the car, and no other PowerSync mode is controlling it, the hold stays on until the car stops charging.

This applies to Scheduled Charging with **Keep home battery for the house** turned on. Your settings don't need changing.

Update through HACS and restart Home Assistant.
