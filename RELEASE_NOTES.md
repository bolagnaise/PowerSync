<!-- release: v2.12.1935 -->

## Smart Schedule counts your solar again

Smart Schedule's solar forecast held back your home battery's full parallel-charge rate in every hour, even when the battery was full or not planned to charge. With a high parallel-charge rate (for example 15 kW), Smart Schedule forecast no solar for the car at all: Solar only showed the car's current charge as the most it could reach, and Cheapest planned every kWh from the grid, while the car was actually charging on spare solar.

The forecast now follows the battery plan. In hours where the optimizer plans to charge the home battery, the parallel-charge rate is still held back, as live Solar Surplus control does. In hours where the battery is full or not charging, the car's forecast gets that solar. Hours beyond the optimizer plan keep the previous behaviour.

When a car is charging outside every planned window (for example on spare solar or free grid power), the EV panel now says "Smart Schedule charging now" with the reason, instead of pointing at a later window as the next one.

Update through HACS and restart Home Assistant.
