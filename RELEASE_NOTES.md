<!-- release: v2.12.2015 -->

## Charge by Time no longer cancels planned battery exports over a tiny shortfall

With Charge by Time on, PowerSync could miss its adjusted battery target by a tiny fraction of a percent, drop the whole plan and stay in self-consumption. Planned exports and grid charging disappeared until a later plan succeeded. This was most likely in Cost Neutral mode with No Idle on.

PowerSync now keeps the plan that gets closest to your target, including its export and charging windows. The battery may still finish a little below the target when solar drops before the deadline.

Update through HACS and restart Home Assistant.
