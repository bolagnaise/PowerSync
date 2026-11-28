<!-- release: v2.12.1878 -->

## Zaptec no longer needs re-authorising after Price Level stops

When the price rose above your EV limit, Price Level stopped a Zaptec charger with a command that also cancelled the charger's authorisation. On chargers that require authorisation, the Zaptec then waited for you to authorise it again in the Zaptec app or with an RFID tag, and PowerSync could not restart charging when the price dropped.

PowerSync now pauses the charger instead, which keeps the authorisation. When the price drops below your limit again, PowerSync resumes the paused charger. A paused Zaptec also now counts as plugged in.

Update through HACS and restart Home Assistant.

## Spread export keeps battery energy for the best export window

With Spread export on, an export planned just before a grid charge (for example before a free-import window) could be moved to after that charge whenever the feed-in rate was the same on both sides. The battery then exported at the base rate in the afternoon, leaving less energy for a later premium-export window such as CovaU SolarMax 6pm–9pm, and exported less before the free refill.

Spread export now only spreads export within the stretch between planned charges, so the planner's choice of when to export is kept. Update through HACS and restart Home Assistant.
