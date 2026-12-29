<!-- release: v2.12.2241 -->

## Powerwall keeps exporting when solar alone reaches your export limit

In a high-price export window, the plan could drop out of **Export** for some slots when forecast solar was enough to reach your export limit without the battery. A Powerwall in self-consumption stores solar before selling it, so the planned export at the best prices could be missed.

- PowerSync now stays in **Export** for those slots. Solar fills the export limit, and only the extra solar charges the battery.
- Slots where solar is just under or over the limit no longer lose their export in the plan.

This applies to Tesla Powerwalls using **Tariff** control (including when **Automatic** picks it) while the battery is above your reserve. It needs an export limit set on the Powerwall itself, no higher than **Maximum grid export** in PowerSync. Without one, the plan stays as it was, because PowerSync's own setting can't hold a tariff-controlled Powerwall to that limit.

Update through HACS and restart Home Assistant.
