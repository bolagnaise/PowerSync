<!-- release: v2.12.2216 -->

## Cars sharing one circuit keep spare time before a must-reach departure

With **Chargers share one circuit** on, Smart Schedule plans a car at the full circuit rate when the other car isn't charging. Power-sharing Tesla Wall Connectors can take over 20 minutes to raise a car from its half of the circuit to that full rate, but a plan that had to reach its target ended exactly at departure. A slow start could leave the car slightly short.

Those plans now finish 25 minutes early when there is time. If there isn't, the car charges for as long as it needs, up to departure. Charging can start up to 25 minutes earlier than before, so a car may use a little less of a free period that falls right before departure.

This applies to two or more Teslas plugged in at home with **Chargers share one circuit** on, and to cars set to reach their target by departure. Update PowerSync and restart Home Assistant.
