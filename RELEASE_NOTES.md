<!-- release: v2.12.2100 -->

## Current Action sensor history no longer dropped

When the optimiser logged "command-mode projection did not converge", its diagnostic details made the Current Action sensor's attributes too large for the Home Assistant recorder. Home Assistant then logged "State attributes for sensor.power_sync_optimization_status exceed maximum size of 16384 bytes" and saved none of that sensor's attributes. The solver diagnostics (`lp_stats`) are now left out of recorder history and stay available on the live sensor, so the remaining attributes are recorded again and the warning stops.

Update through HACS and restart Home Assistant.
