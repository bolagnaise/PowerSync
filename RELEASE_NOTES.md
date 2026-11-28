<!-- release: v2.12.1878 -->

## Zaptec no longer needs re-authorising after Price Level stops

When the price rose above your EV limit, Price Level stopped a Zaptec charger with a command that also cancelled the charger's authorisation. On chargers that require authorisation, the Zaptec then waited for you to authorise it again in the Zaptec app or with an RFID tag, and PowerSync could not restart charging when the price dropped.

PowerSync now pauses the charger instead, which keeps the authorisation. When the price drops below your limit again, PowerSync resumes the paused charger. A paused Zaptec also now counts as plugged in.

Update through HACS and restart Home Assistant.
