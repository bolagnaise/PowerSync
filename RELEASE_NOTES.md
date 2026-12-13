<!-- release: v2.12.2099 -->

## Cost Neutral daily target (optional)

Cost Neutral normally aims for each day's battery earnings to cover your daily supply charge. A new optional **Cost Neutral daily target** ($/day, 0 to 20) lets you set a different target instead. Use it when a plan credit already pays part of the supply charge, for example a daily ZeroHero credit: set the target to what's left. Leave it blank to keep using the daily supply charge. Imports and exports still count the same way, and each day stands alone: a missed target doesn't carry over. It's under Optimization settings, Core goals, in the HA options, the dashboard and the mobile app.

## GloBird ZeroHero: Super Export cap with tariffs that show the super rate

When your tariff (for example one auto-detected from Tesla) already showed the 10c Super Export rate from 6 to 9 pm, the 15 kWh daily Super Export allowance wasn't applied, so the optimiser valued every kWh exported in the window at 10c. The window now uses the tariff's normal feed-in rate plus the Super Export bonus for the first 15 kWh only. The minimum export price check counts that bonus while allowance remains.

Update through HACS, restart Home Assistant and refresh the dashboard.
