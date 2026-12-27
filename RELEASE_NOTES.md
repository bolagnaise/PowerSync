<!-- release: v2.12.2230 -->

## Sungrow batteries recover from a leftover discharge block

PowerSync briefly limits Sungrow battery discharge to 10 W when it holds the battery, for example while a car charges. If that limit was left behind and the inverter did not report its discharge setting, PowerSync mistook the battery's own rating for the setting and skipped the repair. The battery could then sit idle while the house bought power from the grid, even though the plan said self-consumption.

PowerSync now checks whether the battery is actually supplying the house in that case, and restores the normal discharge limit if it is not.

This applies to Sungrow SH hybrid inverters connected by Modbus. Other battery brands are unchanged. Update through HACS and restart Home Assistant. There is nothing to change in settings.
