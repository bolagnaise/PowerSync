<!-- release: v2.12.1880 -->

## Optimiser plan shows what the battery will actually do

The colour strip under the Optimiser plan chart now follows the command PowerSync will send for each slot. Before, any slot where the battery barely moved was drawn as grey **Hold**, even when the plan was **Power the home**. That happened most often in the afternoon, when the battery is full and solar covers the house, and it was misleading with **Disable idle mode** turned on. Grey now appears only for real idle holds.

## Battery goal is one choice in settings

Smart Optimization settings now have a single **Battery goal** choice, **Standard**, **Profit Max** or **Cost Neutral**, in place of two separate checkboxes. Standard is the optimizer's default goal: it plans for the lowest overall cost and values charge kept for later. Your current setting carries over unchanged. Update through HACS and restart Home Assistant.
