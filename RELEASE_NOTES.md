<!-- release: v2.12.1979 -->

## Tesla readings through PowerSync Cloud

When PowerSync changed a Powerwall setting at the same moment it was reading the battery's status through PowerSync Cloud, the reading could fail three times in a row with `authentication_temporarily_unavailable`. Each retry now asks again with fresh details, so these readings recover on the next try instead of failing for the whole cycle.

Update through HACS and restart Home Assistant. No settings change is needed.
