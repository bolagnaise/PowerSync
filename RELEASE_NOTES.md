<!-- release: v2.12.2050 -->

## Full Powerwall now holds during free or negative prices

When a Powerwall reached 100% during free or negative import prices, PowerSync switched it back to self-consumption. The battery then powered the home instead of the cheap grid, and the optimiser charged it back up a few minutes later, again and again. With Local V1R or Automatic control, a full Powerwall now stays at 100% while the grid supplies the home. With Tariff control, the charge command stays on.

The hold needs a known site import limit, either from the gateway or the optimiser's grid import limit. It does not apply while No Idle is turned on. Update through HACS and restart Home Assistant.
