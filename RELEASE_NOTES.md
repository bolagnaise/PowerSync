<!-- release: v2.12.1886 -->

## EV charging on the Today so far card

The Today so far dashboard card now shows how much energy your EV has charged since midnight, listed as EV charged under Home used. It comes from a new EV Charged Today sensor (`sensor.power_sync_ev_energy_today`), which also splits solar and grid energy where PowerSync knows the source.

The row appears when EV charging is configured in PowerSync. It counts charging that PowerSync records in its charging history, including Tesla charging it observes but didn't start. Update through HACS and restart Home Assistant.
