<!-- release: v2.12.2066 -->

## FoxESS Cloud forced discharge covers the house

In FoxESS Cloud API mode, forced discharge set the inverter's discharge power to the export target. FoxESS treats that setting as the inverter's total output, and the house is served first, so household use came out of the export. A 5 kW export with a 2 kW house load sent only 3 kW to the grid. The forced discharge period now caps export at the target and lets the inverter run up to its maximum, so the house is covered and the export stays at the target. If the inverter does not confirm the export cap, the previous behaviour is kept.

FoxESS Cloud API mode only. Modbus connections already held export at the target.

## Solplanet battery control

Solplanet systems can now be controlled through the battery schedule, with export curtailment at the meter. Contributed by browny0.

Update through HACS and restart Home Assistant.
