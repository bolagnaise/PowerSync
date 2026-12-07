<!-- release: v2.12.2010 -->

## GoodWe solar curtailment staying on

On GoodWe systems using **EMS load following (BuyPower 0 W)**, PowerSync could cancel its own solar curtailment when the plan switched between Charge and Self-consumption. Solar could then export at a negative price for up to about 15 minutes. PowerSync now leaves working curtailment in place when the battery is full, and otherwise turns it back on at the next price check, within about five minutes.

Update through HACS and restart Home Assistant. This has been checked in software and still needs confirming on a GoodWe inverter.
