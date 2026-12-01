<!-- release: v2.12.1927 -->

## Fewer false "curtailed" slots in the plan

When exporting paid nothing and the battery was full (for example in a free import window), the plan could mark whole half-hours of spare solar as curtailed at random. That showed up in the **System Curtailment** band of the optimiser chart, even though PowerSync doesn't curtail at 0c. The plan now shows that solar as exported, which is what actually happens. It still plans curtailment when export earnings are negative or an export limit leaves nowhere else for the solar to go. Battery, grid and car charging decisions are unchanged.

Update through HACS and restart Home Assistant.
