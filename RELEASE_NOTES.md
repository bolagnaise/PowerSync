<!-- release: v2.12.2203 -->

## Powerwall gateway sensors no longer rewrite Home Assistant's entity registry

With a Powerwall paired for local access, the v1r Device, v1r Firmware, v1r Network and v1r Internet sensors made Home Assistant save its whole entity registry file about every five minutes. On large installations that added up to several megabytes of disk writes each time.

These sensors now keep their check times and errors in their normal state attributes, so routine refreshes no longer touch the registry.

If the gateway does not answer one of these checks, the sensor now shows Unknown instead of Unavailable. The error and last check time are still in its attributes. If you have an automation that looks for Unavailable on one of these four sensors, change it to Unknown.

Update through HACS and restart Home Assistant.
