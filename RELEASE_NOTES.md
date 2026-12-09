<!-- release: v2.12.2052 -->

## Preserve home battery keeps the Powerwall off the car

With Preserve home battery on during a Price-Level EV charge, a Powerwall above 80% could still supply the car, because its backup reserve hold stops at 80%. Local and Automatic control now hold the Powerwall at 0 W for the rest of the EV charge. Reaching the grid-charge limit during an EV charge also keeps battery discharge blocked instead of returning to self-consumption. Update through HACS and restart Home Assistant.
