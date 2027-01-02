<!-- release: v2.12.2275 -->

## Powerwall: the 0 W hold starts as soon as the battery is full

When import is free or negative, PowerSync holds a full Powerwall at 0 W so the grid supplies the home. It only checked whether the battery was full at each 5-minute plan step or when a new price arrived, so a Powerwall that filled in between could supply the home for up to about five minutes.

PowerSync now starts the hold as soon as its local reading shows 100%. This applies to paired Powerwalls using Local V1R or Automatic, with No Idle turned off and the grid charge limit at 100%.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real Powerwall.
