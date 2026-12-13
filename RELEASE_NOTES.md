<!-- release: v2.12.2097 -->

## Smart Optimization: evening export no longer cut short after a sunny midday

When the battery was already full at midday and solar was above the grid export limit, the plan could treat midday solar export as the battery exporting. It then planned only a short burst of export in the evening high feed-in window (for example AGL Battery Rewards 5–9 pm) and kept most of the battery charge overnight. The plan now keeps the battery full through midday and exports through the whole evening window down to your export floor.

This affects Smart Optimization on all battery brands. Update through HACS and restart Home Assistant.
