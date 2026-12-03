<!-- release: v2.12.1963 -->

## Fewer repeated "Could not find SoC" warnings for EV chargers

When an EV charger has no battery percentage source, such as a generic charger without an EV battery SoC sensor, PowerSync plans with a default 50% and logged a warning about it every 30 seconds. It now logs that warning once, and logs it again only if a reading was found and later lost. Planning behavior is unchanged.

If your car's battery percentage is available in Home Assistant, you can still set it as the **EV battery SoC sensor** in the generic charger's EV charging options. Update through HACS and restart Home Assistant.
