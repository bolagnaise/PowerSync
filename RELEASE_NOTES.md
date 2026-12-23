<!-- release: v2.12.2190 -->

## The home battery's grid charge comes before the cars

- **Change in behaviour:** while the optimiser is charging the home battery from the grid, a car on Smart Schedule only gets import room the battery can't use. Before, the car could be given the optimiser's planned share and borrow the battery's charging power. At the import limit, that slowed the battery's charge.
- If the battery tapers near full, the room it no longer needs goes to the car.
- A car with a departure deadline keeps its priority, as before. A solar-only battery charge doesn't hold the car back.

Update through HACS and restart Home Assistant.
