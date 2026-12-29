<!-- release: v2.12.2245 -->

## Load forecasts can learn from a full month of temperatures

With a weather entity selected, PowerSync adjusts the home load forecast for hot and cold weather. It learns from up to 30 days of your electricity use, but Home Assistant only keeps about 10 days of weather history by default, so the older days had no temperatures to go with them.

PowerSync now saves the temperatures from your selected weather entity and keeps 30 days of them. This gives it more hot and mild days to compare. There is nothing to set up.

It starts with the weather history Home Assistant still has and builds up from there. With the default 10 days, reaching the full 30 takes about 20 more days. If you choose a different weather entity, the saved temperatures start again. Homes without a weather entity selected in PowerSync are not affected.

Update through HACS and restart Home Assistant.
