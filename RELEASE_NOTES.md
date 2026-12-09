<!-- release: v2.12.2063 -->

## Solplanet batteries (monitoring only)

PowerSync can now read a Solplanet battery through the [Solplanet Home Assistant integration](https://github.com/calvinbui/home-assistant-solplanet). Choose **Solplanet** during setup, then **Solplanet integration — monitoring only**, and enter your battery's usable capacity and maximum charge and discharge power. PowerSync shows battery level and power, solar, grid and home load, and plans with them, but never sends commands to the battery or meter. This profile suits a single battery, inverter and meter. Thanks to browny0 for the contribution.

## EV charging in the optimiser plan

The optimiser plan and graph now include more of the ways a car charges:

- **Scheduled Charging mode**: a plugged-in car is planned in its window wherever the price is at or below your ceiling, starting as soon as charging is allowed, as it really does. With **No grid import** it uses solar and the home battery only, and with **Preserve home battery** it never uses the battery.
- **Manual charging sessions** at a fixed rate are planned at that rate until the car is full, or until a timed session ends.
- **Tesla's own charge schedule** no longer hides a car's Solar Surplus charging. Both are planned and share the car's charge and charger.
- **Parallel charging with Solar Surplus**: the battery minimum is now kept for the whole session, not only when charging starts.

Dashboard Solar-only and Limited grid + solar sessions are not in the plan yet.

Update through HACS and restart Home Assistant.
