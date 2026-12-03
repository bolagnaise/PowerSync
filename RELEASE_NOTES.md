<!-- release: v2.12.1958 -->

## Discharge up to keeps running when solar covers the home

When solar rose above the home's use, **Discharge up to** could stop instead of idling on a Powerwall that isn't allowed to export from the battery, or that has no export limit recorded. The battery adds no export in this mode, so those settings no longer stop it. A hard export limit set on the gateway still applies, as it does for Idle. While solar covers the home the battery idles and doesn't charge from the extra solar.

## Discharge up to in automations

Automations can now use **Discharge up to** as a battery action, with an optional target battery level. Older versions of the mobile app can't edit an automation that uses it; update the app first.

Update through HACS and restart Home Assistant.
