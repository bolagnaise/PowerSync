<!-- release: v2.12.1882 -->

## Controlled Calibration is now in Optimiser settings

The v2.12.1879 note said to turn on **Controlled Calibration** under the optimiser's settings, but the PowerSync dashboard's **Optimiser settings** card never listed it, so the switch was only reachable from the LP Optimizer device page in Home Assistant. It now appears in that card with the other optimiser switches.

The switch is for Tesla Powerwall and appears only while **Smart Optimization** is on. A calibration cycle runs only while a gateway paired on your local network reports the request; once the switch is on, its `request_raised` attribute shows whether the Powerwall has asked to calibrate. Update through HACS and restart Home Assistant.

## Enphase production limits are detected more reliably

**PowerSync Inverter Status** now compares an Enphase production limit against the gateway's own installed capacity. Before this change, some systems with older microinverters understated their capacity, so a real production limit could show as not curtailed. Export-limit settings are unaffected. Update through HACS and restart Home Assistant.
