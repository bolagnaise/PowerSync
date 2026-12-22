<!-- release: v2.12.2177 -->

## The home battery now charges before the cars

- **Change in behaviour:** if your Powerwall gateway has a site import limit, a car's charging reservation no longer blocks or slows the home battery's grid charge. The battery charges first, and PowerSync fits the cars into the import room that's left. Your Maximum grid import and Home Power limits still apply to the total.
- Before, a car that had just been started could reserve its full charging power. In a free or cheap window, PowerSync then refused the battery charge ("No grid import headroom for battery charging") while the Powerwall emptied into the car with nothing coming from the grid.
- Without a gateway site import limit, the car's reservation still protects your connection, as before.

## Tesla BLE bridges that report charging power only

- Some Tesla BLE bridges report charging power but not charging current. PowerSync now reads that power as the car's actual draw. Before, while such a car was charging, PowerSync couldn't see how much it was drawing and kept its full reservation.

## Clearer log when a battery charge is refused

- If a battery charge is refused for lack of import room, the log now shows the import limits, home load, solar and reserved car power behind the decision.

Update through HACS and restart Home Assistant.
