<!-- release: v2.12.2027 -->

## FoxESS Cloud stays within its daily API limit

On FoxESS systems connected through FoxESS Cloud, PowerSync could use up the daily FoxESS API allowance, especially on days with long solar curtailment. FoxESS then rejects every call with "Too many attempts" and control stops. PowerSync now checks FoxESS Cloud every 2 minutes instead of every minute, stops re-sending curtailment that is already in place, and stops retrying settings your inverter doesn't support. If FoxESS still reports too many attempts, PowerSync waits 30 minutes before trying again.

FoxESS systems connected over Modbus are unchanged.

Update through HACS and restart Home Assistant.
