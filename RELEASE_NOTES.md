<!-- release: v2.12.1901 -->
## "Limit grid import" now always keeps the car off the grid

Smart Schedule's **Limit grid import** (shown in the app as **Charge from: Solar + home battery**) charges the car from spare solar and the home battery only. Before this release, the car switched to full-rate grid charging whenever the home battery stopped discharging: at its backup reserve, while the optimizer held it idle, or while it charged from solar. Now the car never imports grid power for its own charging, and cheap, free or negative grid prices no longer start it outside its plan.

At the home battery floor the car waits. If you turned off **Stop at battery floor**, the car switches to grid under its normal strategy and price limit once the battery reaches the floor (or its backup reserve, if that is higher), and returns to no grid when the battery rises above it. A car paused because the home battery could not cover it tries again every five minutes while the battery is above its floor.

## The Smart Schedule plan matches what PowerSync actually does

The app now shows the plan PowerSync is running, not a separate estimate made with default settings. Hours the car will charge from the home battery appear as **Home battery** windows, limited to the energy above your floor, and grid hours appear only where grid is allowed. Charging from the home battery is no longer blocked by **Maximum grid price**, and works without Smart Optimization. The "Need X h" warning no longer overstates the time needed, and a car charging from the home battery no longer uses up the other car's share of grid capacity.

## Learned Smart Schedule settings apply again for Teslas

"Learn from my trips" could suggest a charge target below 50%, which Teslas don't accept, so the daily update failed and the learned departure times weren't applied either. Tesla suggestions now start at 50%.

Update through HACS and restart Home Assistant.
