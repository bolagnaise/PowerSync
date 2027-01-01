<!-- release: v2.12.2267 -->

## Powerwall: a brief gateway fault no longer blocks the battery hold for an hour

This affects Powerwall sites with Preferred battery control set to Automatic.

Preserve home battery holds a Powerwall above 80% at 0 W so it doesn't supply your car. If the gateway missed a single reading during a local command, Automatic stopped using that hold for an hour. The backup reserve can't stop discharge above 80%, so the battery could run the house and the car until the hour was up.

PowerSync can now use the hold again after 15 minutes, once the gateway is reporting the battery level. Charging and exporting still use Tariff for the full hour after a fault. The same change applies to other 0 W holds, such as planned idle periods.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real Powerwall.
