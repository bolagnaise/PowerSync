<!-- release: v2.12.2271 -->

## Powerwall: a full battery is held during negative prices even if an old settings update is unresolved

This affects paired Powerwalls that have an unresolved Powerwall settings update, shown under **Settings > System > Repairs**.

When the Powerwall is full and import is free or negative, PowerSync holds it at 0 W so the grid supplies the home. An unresolved settings update blocked that hold, although charging still worked, so the full battery supplied the home instead. The hold doesn't change any Powerwall settings, so the unresolved update no longer blocks it. The same change applies to other 0 W holds, such as planned idle periods.

If the hold is refused for another reason, the log now names that reason instead of listing several possibilities.

Update through HACS and restart Home Assistant. The Repairs notice stays until you resolve it. This has been tested in software but not yet on a real Powerwall.
