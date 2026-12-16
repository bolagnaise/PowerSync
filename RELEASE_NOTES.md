<!-- release: v2.12.2128 -->

## GloBird ZeroCharge: 50 kWh a day is a fair-use guide, not a cap

GloBird's ZeroCharge free window lists about 50 kWh a day. That figure is a fair-use guide, not a hard limit. PowerSync used to add it up over the month and stop free grid charging once the monthly total was reached, which priced the rest of the window as paid import.

PowerSync now treats every kWh in the ZeroCharge window as free and never stops charging at the guide. The setting is renamed "ZeroCharge daily fair-use guide (kWh)" and is only shown for reference. Update through HACS and restart Home Assistant.
