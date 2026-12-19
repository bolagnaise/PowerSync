<!-- release: v2.12.2153 -->

## Powerwall stays at 0 W for the whole idle slot

On a Powerwall with Local V1R or Automatic control, an idle slot holds the battery at 0 W. Every time the optimiser rechecked the plan during the slot, it mistook its own 0 W hold for an old force charge and cancelled it. The Powerwall went back to its normal mode and powered the house for a few seconds before the hold started again. This repeated about every 30 seconds, so the battery discharged through much of each idle slot. When the battery was full, the log also filled with "Canceling active force charge — live SOC 100.0% reached grid-charge cap" warnings.

The optimiser now renews the idle hold without ending it. Leaving the idle slot still returns the Powerwall to normal operation. Update through HACS and restart Home Assistant.
