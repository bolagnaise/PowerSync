<!-- release: v2.12.2137 -->

## Powerwall pairing now saves the gateway ID

On some Tesla accounts, pairing with **Pair Powerwall Gateway** appeared to succeed but did not save the gateway ID. The notification showed gateway `None`, Local Paired stayed on, and every Local V1R action (force charge, optimiser commands) failed with "Paired Powerwall LAN client is unavailable".

Pairing now looks up the gateway ID for your configured energy site, also checking the site details when the product list leaves it out. If it still cannot find the ID, pairing stops with a clear message before registering a key, instead of reporting success.

If you were affected, update through HACS, restart Home Assistant, then press **Pair Powerwall Gateway** again and toggle the DC isolator when asked. The notification should now show your gateway ID instead of `None`.
