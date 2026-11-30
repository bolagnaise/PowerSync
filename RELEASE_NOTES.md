<!-- release: v2.12.1903 -->
## Smart Schedule is now one short list of settings

Each car's Smart Schedule now has just these settings:

- **Charge from**: **Cheapest** (spare solar first, then grid at or below your price limit), **Solar + home battery** (never the grid; spare solar, then the home battery down to your floor), or **Solar only** (spare solar only).
- **Keep home battery above** and **Use grid after the floor to be ready by departure**, for Solar + home battery.
- **Target** and a **departure time** for each weekday.
- **Maximum grid price** and **Must reach target by departure**, shown only when the car may use grid.
- **Learn from my trips**.

The per-day battery and grid rules, **Minimum battery to start**, **Prefer Solar** and the separate strategy choice are gone. Your settings are converted automatically on update, and anything that changes is listed once in the Home Assistant log. **Solar only** now never uses the grid, even when grid power is free.

The dashboard's Smart Schedule editor is now one section with a single Save. Older versions of the PowerSync app keep working, but saving a per-day battery or grid rule from them now asks you to update the app.

## Spare solar always charges the car first

With every **Charge from** option, spare solar now starts the car whenever there is enough of it, even outside the planned charging times and with **Must reach target by departure** on. Arriving home on a sunny afternoon, the car charges from the sun instead of exporting it, and anything still needed by your departure comes later from cheap grid or the home battery.

Update through HACS and restart Home Assistant.
