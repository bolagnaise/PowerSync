<!-- release: v2.12.1999 -->

## EV dashboard explains an empty Smart Schedule plan

When Smart Schedule could not fit any charging window before a car's departure time within its price and site limits, the EV Charging card said "Smart Schedule plan is stale; waiting for a refreshed plan", even though the plan had just been recalculated. The card now says that no window fits before the departure time, shows the planner's reason, and points to the departure time, target and maximum grid price settings. Update through HACS and restart Home Assistant.
