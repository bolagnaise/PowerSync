<!-- release: v2.12.2056 -->

## Power the home can now run for up to 12 hours

The manual Power the home control (self-consumption) now accepts longer one-off runs, up to 12 hours. Use it to keep the battery powering the house through a hot afternoon or demand period instead of following the plan. In the PowerSync dashboard's Controls, the Run for chips now include 8h and 12h. The `power_sync.set_self_consumption` action accepts 5 to 12 hours in one-hour steps.

The 8h and 12h chips apply to Power the home only. Charge, Discharge and Hold charge keep their existing duration limits, and the optimiser's own plan is unchanged. Update through HACS and restart Home Assistant.
