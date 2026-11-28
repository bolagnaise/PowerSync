<!-- release: v2.12.1877 -->

## Sungrow no longer logs a 0 W error after each restart

Some Sungrow inverters reject a 0 W charge or discharge limit and accept their 10 W minimum instead. PowerSync already switched to 10 W after the first rejection, but it forgot this on every Home Assistant restart, so each restart logged one Modbus error for each limit.

PowerSync now remembers the rejection for that inverter across restarts and sends 10 W directly. Battery holds behave the same as before.

Update through HACS and restart Home Assistant.
