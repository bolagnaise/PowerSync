<!-- release: v2.12.2093 -->

## Powerwall: Tariff charging runs beside the car under a gateway site import limit

With Preferred battery control set to Tariff, a Solar Surplus or other PowerSync-managed EV session could still stop every battery grid charge with "Cloud tariff charging cannot reserve shared EV headroom" when the Powerwall gateway had its own site import limit, or when PowerSync could not read the gateway's settings.

The gateway already keeps the site under its own import limit by slowing battery grid charging, with the car's draw counted, so PowerSync no longer refuses in that case. An unreachable gateway or a failed settings read no longer blocks either. The refusal now applies only to a limit PowerSync has to hold itself: a Home Power mains limit, or **Maximum grid import** when the gateway does not report a limit at or below it. Update through HACS and restart Home Assistant.
