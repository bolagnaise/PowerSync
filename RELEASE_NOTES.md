<!-- release: v2.12.2211 -->

## Tesla solar curtailment reacts sooner when Never is not being followed

A Powerwall 3 can keep reporting its export rule as Never while solar is still going to the grid. PowerSync trusted that report and could wait up to 15 minutes before sending Never again, even when it could see the site exporting.

When solar curtailment is active and a check finds more than 100 W going to the grid, PowerSync now sends Never again on that check. Checks run about every 5 minutes, so a short export between checks is still possible. If export continues after two extra attempts, PowerSync goes back to sending it every 15 minutes.

This applies to Tesla Powerwall sites using solar curtailment. Update through HACS and restart Home Assistant.
