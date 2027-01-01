<!-- release: v2.12.2264 -->

## Powerwall: a full battery is held when the price turns negative mid-interval

This affects Powerwall sites with Preferred battery control set to Automatic or Local V1R and No Idle turned off.

When import is free or negative, PowerSync holds a full Powerwall so the grid supplies the home. If the live price turned free or negative partway through a 5-minute interval, PowerSync could update the plan but still check the older price before holding the battery. The hold was skipped without a message, and the battery powered the home instead. The check now uses the live price.

If the hold is refused, for example while solar is still shutting down, PowerSync now tries once more after a minute instead of waiting for the next interval. The reason is logged as a warning, so it shows without debug logging.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real Powerwall.
