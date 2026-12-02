<!-- release: v2.12.1939 -->

## Dashboard no longer says "Exporting to the grid" when the battery isn't

When the optimiser's plan said export but no discharge command was active, for example just before the command started or after it ended, the Right now card still said "Exporting to the grid." even while the battery was charging from solar. The headline now describes what the battery and grid are actually doing and adds "The plan is to export now, but the battery is not exporting." A real export and an active discharge command keep their usual wording.

## Correct next step while the optimiser is discharging

While an optimiser discharge command was running, "Next it will…" on the Right now card and the plan's Next control chip skipped the plan's switch to powering the home and named the following day's export instead, for example "Next it will export at Thu 5:00 PM". Both now show the plan's next change, such as powering the home when the export ends. This only changes dashboard text, not battery control. Update through HACS and restart Home Assistant.
