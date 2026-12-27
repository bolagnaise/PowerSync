<!-- release: v2.12.2223 -->

## Stop the car as soon as the home battery has to help

When spare solar drops too low, Solar Surplus turns the car down to its minimum and waits out the stop delay before stopping. Your home battery can feed the car during that wait.

A new Solar Surplus setting, **Stop straight away if home battery is discharging**, skips the wait. It is off by default.

- It only works for a Tesla set up as **Tesla BLE (ESPHome)**. It is ignored for other chargers, and when PowerSync also has a cloud connection to the car, because the extra stops and starts would use up cloud command credits.
- It doesn't change Smart Schedule.
- Expect more stopping and starting on cloudy days. The car starts again after your usual start delay.

Find it in the Solar Surplus settings on the PowerSync dashboard. Install the update and restart Home Assistant.
