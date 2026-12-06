<!-- release: v2.12.1995 -->

## Profit Max no longer holds the battery while solar is curtailed

With Profit Max on, PowerSync sometimes stopped the battery charging so spare solar could be exported. If curtailment was blocking export at the same time, that solar couldn't go to the grid or the battery, so the inverter cut solar back to match the house load while the battery wasn't full. PowerSync now lets the battery charge whenever curtailment is active or the feed-in price is below your curtailment threshold. Update through HACS and restart Home Assistant.
