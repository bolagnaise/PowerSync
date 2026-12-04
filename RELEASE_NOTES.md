<!-- release: v2.12.1980 -->

## Tesla Grid Export Rule select

When a Powerwall refused a change made with the Grid Export Rule select, Home Assistant still reported it as successful, so automations and Node-RED flows assumed the new rule was in place. The select now shows an error with the reason when the change was refused or could not be confirmed, so automations can see that it failed.

Update through HACS and restart Home Assistant. No settings change is needed.
