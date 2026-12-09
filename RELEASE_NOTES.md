<!-- release: v2.12.2058 -->

## Home battery no longer powers the car when the mains limit is full

When a car charging from the grid used all of your **Mains limit per phase**, PowerSync stopped a planned home battery charge and switched to self-consumption. The home battery then drained into the car during a cheap slot it was meant to fill. PowerSync now holds the home battery instead (Conserve on GoodWe), so the grid charges the car and the battery keeps its energy for later.

If the house and car together would go over the mains limit, or the inverter does not confirm the hold, PowerSync still uses self-consumption so the battery can protect your main fuse. Update through HACS and restart Home Assistant.
