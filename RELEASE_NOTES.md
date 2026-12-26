<!-- release: v2.12.2219 -->

## Storm Watch and Off-Grid EV Reserve no longer hidden (Tesla Powerwall)

PowerSync could hide **Storm Watch** and **Off-Grid EV Reserve** on Powerwall sites that support them, and refuse the matching actions. It now shows each control when Tesla says your site supports it.

- **Off-Grid EV Reserve** is the Powerwall level below which Tesla stops charging a car during a grid outage. A higher value keeps more for the house.
- **Storm Watch** lets Tesla charge the Powerwall ahead of severe weather.
- If Tesla says your site doesn't support one of them, it stays hidden.

PowerSync doesn't change either setting for you. If you have an automation that sets one of them, it may start working after this update, so check it first.

Update through HACS and restart Home Assistant.
