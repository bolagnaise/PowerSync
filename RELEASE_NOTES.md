<!-- release: v2.12.1974 -->

## The day ahead: spike certainty, one cost figure and natural times

The **The day ahead** story in AI plan explanations now matches how firm a spike is. On Amber, PowerSync passes on Amber's own label for each interval, so the story says "Amber flags a potential export price spike to $3.50/kWh around 6 pm" when Amber marks it as potential, and only calls it a spike when Amber does. Without a label, prices are described as forecast to jump.

The story's only dollar figure is now the plan's own comparison with the baseline, the same figure as **Expected outcome**: for example, "Overall, today is expected to come out $12.94 better than the baseline." It no longer quotes what an export is worth next to a cost line that didn't obviously match. Times also read more naturally, such as "6 pm" and "from 6 to 8 pm".

Update through HACS, restart Home Assistant, then refresh the explanation.


## Powerwall Automatic mode reacts to 5-minute price flips

On hot, spiky days Amber prices can jump in a single 5-minute interval. Before, a Powerwall in **Automatic** control could keep charging or exporting for a minute or more after the plan changed. The Tesla tariff route needs a cloud upload and a confirmed restore at each end. Another 20-minute minimum hold could keep a charge going through a short price spike.

Automatic now picks the route by how long the window lasts, not just how much power it needs:

- **Short windows use Local V1R.** If the plan's current charge or export block has 15 minutes or less left, PowerSync drives the battery over your local network. It starts and stops in seconds, at up to the gateway's local limit (normally 10 kW).
- **Long windows still get full power.** Longer blocks keep using the Tesla tariff route for full-rate charging or export. If a short block turns into a long one, the next plan hands it to the tariff route.
- **No minimum hold on Local V1R.** A local charge or export stops as soon as a fresh plan says so.
- **Price flips re-plan straight away.** If the live Amber price moves 10c/kWh or more against a running optimiser charge or export, PowerSync re-plans immediately instead of waiting for the next 5-minute boundary. This applies to Local V1R and Automatic. Tariff-only control is unchanged.

This needs a paired local Powerwall gateway with Tesla control set to **Automatic**. If gateway data is stale, export is at low battery, or an export guard is active, PowerSync keeps using the tariff route. Update through HACS and restart Home Assistant.
