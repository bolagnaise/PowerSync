<!-- release: v2.12.2220 -->

## Looks for hidden solar before the Powerwall is full (Tesla Powerwall)

If you use **Raise the car's rate while export is blocked**, PowerSync can now try the car at a higher rate from 90% instead of waiting for 99%. Near the top a Powerwall often charges slowly, which can leave solar unused that your car could take.

- It starts early only when the Powerwall has charged at 1 kW or less for about a minute, and is at least 2 points above your home battery minimum. It can also start a parked, plugged-in car.
- After each trial, the car drops back far enough to leave the Powerwall charging slowly.
- Slow charging can also just mean there isn't much sun, so some trials will find nothing. PowerSync then waits longer before trying again.
- Each trial can still draw several kW from the Powerwall or grid, usually for a minute or two. To limit that, lower the car's maximum charging amps.

If **Charge the car and home battery together** is on, trials still wait for 99%, because that setting keeps solar for the battery.

The setting is off by default, under Automatic solar charging on the PowerSync dashboard. This has been tested in simulations, not yet on a real Powerwall and car.

Update through HACS and restart Home Assistant.
