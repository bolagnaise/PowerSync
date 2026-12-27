<!-- release: v2.12.2233 -->

## Powerwall plans include solar charging during a manual discharge

If you started a manual discharge while solar was producing more than your export limit allows, the Smart Optimization plan ignored the extra solar. It showed the battery staying flat, or draining, for the whole discharge. In reality, a Powerwall fills the export limit from solar first and charges from what is left.

The plan now works the same way. For example, with 7.4 kW of solar, 1.4 kW of home use and a 5 kW export limit, it plans about 1 kW of battery charging, so the forecast charge level rises. The battery is only planned to add power when solar alone does not reach the limit.

This applies to Tesla Powerwall when PowerSync knows your export limit. If the plan still looks flat, set **Maximum grid export** in kW under **Site limits & dispatch** in the Smart Optimization settings. The change affects the forecast and the plan after the discharge ends, not how the discharge itself runs. Other battery brands are unchanged. Update through HACS and restart Home Assistant.
