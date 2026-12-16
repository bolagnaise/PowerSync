<!-- release: v2.12.2123 -->

## Tesla backup reserve no longer creeps up on busy export days

On days when the optimiser switched between exporting and self-consumption many times, the Powerwall backup reserve could climb about 1% at a time (for example 5% to 6%, 7% and higher) while PowerSync's settings still showed the original value. Tesla reports a new reserve with a delay, so PowerSync mistook a value it had just written itself for a reserve set in the Tesla app.

PowerSync now remembers the reserve values it wrote in the last 20 minutes and does not adopt those readings, so it restores your configured reserve instead. A reserve you change in the Tesla app is still picked up. If your reserve has already drifted, set it once in PowerSync (Backup Reserve) after updating. Thanks to JugzMoody for the fix. Update through HACS and restart Home Assistant.
