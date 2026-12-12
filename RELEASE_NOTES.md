<!-- release: v2.12.2096 -->

## Solplanet: battery export leaves room for solar

Thanks to browny0. When PowerSync asks a Solplanet battery to export, it now watches live solar and battery power and trims the battery's discharge so solar isn't curtailed when the inverter is near its AC limit. It raises the battery again gradually as room frees up, and every five minutes briefly lowers it by 200 W to check for hidden solar. If readings go stale it holds the last limit. When both live solar and the forecast are under 200 W, the full requested export is used.

Two new Solplanet settings: **Inverter efficiency** (default 94%) and **Dynamic adjustment of battery output to avoid PV curtailment** (on by default). Turn the adjustment off in the Solplanet options to keep the previous behaviour. Update through HACS and restart Home Assistant.
