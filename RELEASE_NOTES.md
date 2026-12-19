<!-- release: v2.12.2146 -->

## EV session costs now count only the grid power the car actually used

When your car charged partly from solar and partly from the grid, PowerSync could price the whole session at the grid import price, so the session cost came out much higher than your bill. Readings where the source was unclear were costed at zero instead.

Each reading is now split by the measured site import. The grid part is costed at your import price, and the solar part at your feed-in price. Energy that came from a discharging home battery is never counted as solar. This applies to new readings from PowerSync-managed EV charging. Sessions already recorded keep their old costs.

Update through HACS and restart Home Assistant.
