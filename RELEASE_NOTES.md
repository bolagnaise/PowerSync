<!-- release: v2.12.2059 -->

## Every Run for control now goes up to 12 hours

The **8h** and **12h** **Run for** presets in the dashboard's **Controls** now work for **Charge**, **Discharge** and **Hold charge**, as well as **Power the home**. Before, they applied to Power the home only. **Hold charge** also accepts 5 to 12 hours through the `power_sync.hold_battery_soc` service.

When the time is up, PowerSync goes back to normal planning on its own, or you can tap **Restore normal** to end it early. Charge and Discharge still respect your inverter's own limits and show an error if it can't run that long. Amber SmartShift overrides stay limited to 4 hours. Update through HACS and restart Home Assistant.
