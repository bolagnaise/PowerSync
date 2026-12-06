<!-- release: v2.12.2000 -->

## Home battery stays for the house while the car charges from the grid

When a car charges from the grid in a cheap window, the optimiser now decides slot by slot whether the home battery should help. If the battery's energy is worth more later, for example to run the house through a dearer morning, the battery holds and the car charges from the grid. Solar can still charge the battery during a hold. When prices are flat, the battery keeps helping as before. Preserve Home Battery still means the battery never feeds the car. There is no new setting.

The hold uses each battery's no-discharge mode, so it also works on GoodWe, where the normal idle mode would still discharge. Batteries without a reliable hold, or with Disable Idle turned on, keep the previous behaviour. On Tesla, the hold works together with the battery hold used when a Powerwall charge is refused while PowerSync charges a car.

Update through HACS and restart Home Assistant.
