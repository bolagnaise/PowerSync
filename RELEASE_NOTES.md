<!-- release: v2.12.2247 -->

## Confirm your export limit from the PowerSync dashboard

The **Export limit is enforced by my network or inverter** option added in v2.12.2246 was only in Home Assistant's Configure form. It is now in the PowerSync dashboard too, in the Smart Optimization settings under **Site limits & dispatch**, below **Maximum grid export**.

- If your Powerwall already has its own export limit that covers your setting, the dashboard now says so instead of showing the option. You don't need it in that case.
- It is still off by default. Turn it on only if something outside PowerSync really holds export to that value. If not, the battery can export above it.

This applies to Tesla Powerwalls. The option is not in the mobile app yet.

Update through HACS and restart Home Assistant.
