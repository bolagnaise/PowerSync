<!-- release: v2.12.1972 -->

## Tesla charging: clearer log when PowerSync holds a restart

Sometimes PowerSync won't restart a Tesla after stopping it, because it couldn't get an up-to-date reading of the car's charging state from Tessie, Teslemetry or Tesla Fleet. Until now the debug log only said "read_unavailable". It now also says which check failed, for example a reading older than the restart attempt, missing charging fields or a provider error. That makes these holds much quicker to diagnose. Charging behaviour hasn't changed.

Update through HACS and restart Home Assistant.
