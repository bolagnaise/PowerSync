<!-- release: v2.12.2213 -->

## Solar Surplus can start the car while Tesla export is set to never

When solar curtailment set a Powerwall's grid export rule to never, a full battery and zero export hid the solar your panels could still make. Solar Surplus only recognised this if the site's own export limit was zero, so on sites with a higher limit the car stayed plugged in without charging.

PowerSync now treats the never rule as zero export. Once the Powerwall is full, Solar Surplus can try the car at its minimum charge rate and keep it going while solar covers it. If the trial draws on the grid or the home battery, it stops and tries again later. The Export Limit Clamped sensor now turns on in this situation too.

While export is blocked, PowerSync cannot measure how much more solar is available, so the car may stay near its minimum rate.

This applies to Tesla Powerwall homes using Solar Surplus charging. Update through HACS and restart Home Assistant.
