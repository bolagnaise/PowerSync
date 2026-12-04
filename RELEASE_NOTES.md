<!-- release: v2.12.1968 -->

## Tesla charging no longer stops after one lost charge-current change

If a charge-current change sent through Tessie, Teslemetry or the Tesla Fleet integration got no confirmation (for example "Failed to connect"), PowerSync held every later command for that car until it saw the car stopped. While the car kept charging, Solar Surplus gave it no surplus and stopped it about five minutes later as "insufficient surplus", even with plenty of solar available. If you restarted charging yourself, it was stopped again the same way.

A charge-current change can't start or stop charging, so PowerSync now clears that kind of unconfirmed change within about a minute and carries on adjusting the car normally. Unconfirmed Start and Stop commands are still checked before control resumes. Update through HACS and restart Home Assistant.
