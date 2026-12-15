<!-- release: v2.12.2116 -->

## Smart Schedule solar charging follows the plan when the home battery is charging

When Smart Schedule planned to charge your car from solar and planned no charging for the home battery in that period, the car could stay idle while the plan showed it charging. In self-consumption the home battery takes the spare solar first, and with **Measure spare solar using** set to **Solar production and household load**, or with **Charge the car and home battery together** turned on, live charging counted that battery charge as unavailable, so the car never started.

In those planned solar periods the car can now use solar that is going into the home battery, up to the planned charging power. When the plan also charges the home battery, and in standalone Solar Surplus charging, your settings work as before. Battery discharge and grid import are still never counted as solar.

Update through HACS and restart Home Assistant.
