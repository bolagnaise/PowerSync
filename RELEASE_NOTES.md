<!-- release: v2.12.2263 -->

## Powerwall: a full battery no longer powers the home after a failed command on Automatic

This affects Powerwall sites with Preferred battery control set to Automatic.

When import is free or negative, PowerSync holds a full Powerwall so the grid supplies the home. After a gateway or cloud battery command fails or is refused, Automatic switches to Tariff for a while and cannot use that hold. It also stopped the Tariff charge at 100%, so the battery powered the home and was charged back up later.

Automatic now keeps the Tariff charge on in that situation, as the Tariff setting already does. It ends when the free or negative price ends. Charge limits below 100% and grid import limits still apply.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real Powerwall.
