<!-- release: v2.12.1967 -->

## The day ahead in AI plan explanations

AI plan explanations now open with **The day ahead**: a short, friendlier story of the next 24 hours, for example "Export prices are forecast to spike to $3.50/kWh around 6:00 pm. The plan charges the battery to 92% by 3:00 pm, then exports about 10 kWh between 6:00 pm and 8:00 pm, worth about $23.50."

PowerSync works out every fact in the story from your saved plan: price spikes and the export price peak, the main charge and export phases with their battery levels and energy, and the day's battery range. The AI provider only puts those facts into words and must say which ones it used. If its story contains any number or time that is not in those facts, PowerSync shows a plain story built from the same facts instead, so the explanation cannot drift from the plan. Times now read as local clock times, with the weekday for a later day, instead of raw dates like 2026-12-04.

The story appears on the Smart Optimization dashboard and in PowerSync Mobile 1.0.20. Update through HACS, restart Home Assistant, then generate or refresh the explanation.
