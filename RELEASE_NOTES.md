<!-- release: v2.12.1954 -->

## New Powerwall option: Discharge up to

Advanced battery controls on a locally paired Powerwall now include **Discharge up to**. You enter the most the battery may discharge, and it covers only what the home needs after solar, up to that amount. When solar rises, the battery backs off instead of exporting to the grid, and if solar covers the home it idles. An optional target battery level stops it at that percentage.

It adjusts about every 10 seconds, so brief import or export can still happen when load or solar changes quickly. **Fixed power** is unchanged and still holds the exact watts you set. The optimiser does not use this option.

Update through HACS and restart Home Assistant.
