<!-- release: v2.12.1880 -->

## Optimiser plan shows what the battery will actually do

The colour strip under the Optimiser plan chart now follows the command PowerSync will send for each slot. Before, any slot where the battery barely moved was drawn as grey **Hold**, even when the plan was **Power the home**. That happened most often in the afternoon, when the battery is full and solar covers the house, and it was misleading with **Disable idle mode** turned on. Grey now appears only for real idle holds.

## Battery goal is one choice in settings

Smart Optimization settings now have a single **Battery goal** choice, **Standard**, **Profit Max** or **Cost Neutral**, in place of two separate checkboxes. Standard is the optimizer's default goal: it plans for the lowest overall cost and values charge kept for later. Your current setting carries over unchanged. Update through HACS and restart Home Assistant.

## Enphase inverter status shows a held power limit

PowerSync could not read the power limit it sets on an Enphase IQ Gateway, so the **Inverter Status** sensor said the system was running even while a load-following limit was still holding solar back. After a restart, PowerSync then never lifted that limit, even when export prices recovered or curtailment was turned off. The sensor now shows the gateway limit (`dpel_enabled`, `dpel_limit_type`, `dpel_limit_w`) and reads **curtailed** while a PowerSync production limit is active, so PowerSync releases it again. Export limits set by your installer are shown but never changed.
