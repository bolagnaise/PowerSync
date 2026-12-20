<!-- release: v2.12.2162 -->

## Use your own EV battery sensor with a Sigenergy charger

A Sigenergy EVAC is an AC charger and can't read the car's battery level, so **EV Battery Level** stayed unknown even with an **EV battery SoC sensor** set. That sensor, and its fallback, now feed a Sigenergy EVAC with **Enable generic charger** off. They also cover an EVDC when the charger reports nothing; the EVDC's own reading still wins.

The reading drives **EV Battery Level**, the EV display, Smart Schedule and Price Level. If a Generic or OCPP charger is also enabled, the sensors aren't shared, because they may describe that charger's car. Update through HACS and restart Home Assistant.
