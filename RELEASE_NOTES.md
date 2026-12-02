<!-- release: v2.12.1949 -->

## Controlled Calibration: refill in the same cheap slots the optimiser would use

Controlled Calibration no longer sets its own rules for refilling the battery after the drain. It ranks every slot in the forecast by what its energy costs. Solar is priced at the export it gives up and grid power at the import price. It then takes the cheapest slots until there's enough energy to fill the battery. On dynamic pricing such as Amber, where the cheapest price might be 8c during the day rather than free, it charges from solar and those daytime prices, not overnight grid.

Tesla sets no deadline for the refill, and now neither does PowerSync when the forecast can't fill the battery cheaply. Instead of buying energy at whatever price is available, it waits and checks again as new forecasts arrive. A refill now gets up to 7 days before PowerSync gives up on the cycle. The drain still gets 72 hours.

Update through HACS and restart Home Assistant.
