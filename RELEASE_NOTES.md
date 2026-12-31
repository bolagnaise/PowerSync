<!-- release: v2.12.2261 -->

## Tesla: force charging stops and starts less when the plan moves

When a new plan moved a Tesla Powerwall charge by a few minutes, the optimiser stopped the charge and started it again later. The 20-minute minimum it uses to prevent this was not being applied to charges that run through a Tesla tariff.

A charge that has started now runs for at least 20 minutes if the plan still charges within the next two hours at the same or a higher price. It still stops early when the price rises, or for a charge limit, blackout time, demand window or planned export. The trade-off is that you may sometimes buy a little grid power that solar could have supplied.

This does not apply to local Powerwall control, or while PowerSync is saving the battery for a scheduled car charge.

## Tesla: a notification when a force discharge isn't working

If Tesla confirms a force discharge but the Powerwall has not discharged after about 5 minutes, PowerSync now sends a notification. It only tells you; it does not send the command again. If this happens, check the mode in the Tesla app.

This covers discharges that run through a Tesla tariff. It won't alert if the battery is only supplying your home.

Update through HACS and restart Home Assistant when no force charge or discharge is running. There are no settings to change.
