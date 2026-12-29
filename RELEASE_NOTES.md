<!-- release: v2.12.2242 -->

## Load forecasts now learn from hot and cold weather properly

With a weather entity selected, PowerSync adjusts the home load forecast for temperature. During a run of similar weather, such as a week of sunny days, it was missing almost all of the past temperature readings. The adjustment often never switched on, so a hot day with the air conditioning running was forecast like an ordinary one.

- PowerSync now uses every temperature your weather entity recorded, even when the condition stays the same.
- If the weather forecast isn't available straight after a restart, PowerSync tries again at the next refresh. Before, the adjustment could stay off until PowerSync was reloaded.

The adjustment learns from the weather history Home Assistant keeps, which is 10 days by default. It works best once that includes both hot and mild days. Homes without a weather entity selected in PowerSync are not affected.

Update through HACS and restart Home Assistant.
