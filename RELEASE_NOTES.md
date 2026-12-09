<!-- release: v2.12.2060 -->

## Full Powerwall hold now works on sites without an import limit

v2.12.2050 holds a full Powerwall during free or negative import prices so the grid supplies the home, instead of the battery covering the home and charging back up. On sites where neither the gateway nor PowerSync has a grid import limit set, that hold was refused and the Powerwall went back to self-consumption. The same refusal affected other 0 W holds, such as Idle slots and **Preserve home battery** above 80%.

These holds now also run when the gateway reports no import limit and PowerSync's **Maximum grid import** is unset or 0. Import limits that are set are still enforced. This covers Tesla Powerwall on Local V1R or Automatic control with No Idle turned off. Update through HACS and restart Home Assistant.
