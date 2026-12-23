<!-- release: v2.12.2192 -->

## Set up each car's charging from the Home Assistant EV panel

You could turn on Solar Surplus in Home Assistant, but it had no car to charge until each car's settings were saved in the mobile app. The EV panel now has a **Car settings** section where you can set these for each car:

- Solar Charging on or off
- Priority (primary or secondary)
- Minimum and maximum charge rate in amps
- Phases and voltage

These are the same settings as in the mobile app, so a change in one shows in the other.

A Tesla marked **Not saved yet** has no saved settings. Open it, check the values and select **Save**. Solar Surplus must also be on under **Modes** before cars charge automatically from spare solar.

If you use a non-Tesla charger, save that charger's settings in the mobile app first. Until then, Home Assistant does not offer to set up a new Tesla, because doing so would stop Solar Surplus using the charger.

Update through HACS and restart Home Assistant, then refresh your browser.
