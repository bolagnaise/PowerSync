<!-- release: v2.12.2239 -->

## Evening exports stay in the plan when the battery starts the day below its reserve

If your battery was below its optimiser reserve, PowerSync could remove every planned export for the next two days, even with plenty of solar on the way and a high export price in the evening. It mostly affected batteries filled almost entirely from solar, because their stored energy costs next to nothing.

- PowerSync now counts the charging it expects before the evening, so the export stays in the plan.
- It still won't plan a battery export until the battery is back above your reserve.

This applies to all battery brands using Smart Optimization. There are no settings to change. Update through HACS and restart Home Assistant.
