<!-- release: v2.12.2118 -->

## Battery export now respects your minimum export price at the live price

With a minimum battery export price set, PowerSync could keep exporting from the battery after the real feed-in price dropped below it. On Localvolts, each 5-minute price is published a few seconds after PowerSync plans the interval, so the plan used the forecast price, and once an export had started PowerSync ignored the live price until its next re-plan.

Now, on Amber and Localvolts, if the live feed-in price for the current interval falls below your minimum export price while the optimiser is exporting, PowerSync re-plans straight away and stops the battery export. Natural solar export is unchanged, and a minimum of 0 keeps the previous behaviour.

Update through HACS and restart Home Assistant.
