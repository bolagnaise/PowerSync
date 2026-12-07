<!-- release: v2.12.2008 -->

## GoodWe solar export at negative prices

GoodWe systems using **EMS load following (BuyPower 0 W)** could keep exporting solar at a negative price when the battery was full and the plan still said Charge. PowerSync now ends that charge so solar curtailment can start. A charge you start yourself keeps running.

Solar curtailment was also refused on GoodWe systems where PowerSync uses the existing Home Assistant GoodWe connection for both readings and control. It now follows your solar curtailment setting.

Update through HACS and restart Home Assistant. This has been checked in software and still needs confirming on a GoodWe inverter.
