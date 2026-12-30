<!-- release: v2.12.2252 -->

## Plan card shows past battery activity correctly

The coloured strip under the plan chart could show **Charge** or **Solar charge** for a period when your battery was actually exporting. Each 15-minute block was coloured from a single reading. With 5-minute prices, an export can pause for about a minute at each price change, and that reading could land in the pause every time.

Each past block, and the **Battery** readout when you point at it, now shows what the battery was doing for most of those 15 minutes.

This changes the display only; battery control works as before. Update through HACS, restart Home Assistant, then refresh the dashboard page.
