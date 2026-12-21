<!-- release: v2.12.2169 -->

## Clearer Tesla rate plan details in debug logs

With debug logging on, each Tesla site refresh now records which rate plan both of Tesla's tariff fields hold. This helps support confirm whether a plan restored after a force charge or discharge was actually applied. The change adds logging only and does not alter how PowerSync controls your Powerwall.

Update through HACS and restart Home Assistant.
