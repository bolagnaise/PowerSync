<!-- release: v2.12.1930 -->

## Tesla commands use Tesla Fleet before Teslemetry credits

If one car is set up in both the Tesla Fleet and the Teslemetry integration, PowerSync could send that car's charging commands and wake-ups through Teslemetry, using up your Teslemetry command credits even though Tesla Fleet was available. PowerSync now sends them through Tesla Fleet and uses Teslemetry for that car only when its Fleet controls are unavailable. A paired Tesla BLE bridge is still tried first.

When Teslemetry runs out of credits, Tesla Fleet commands for the same car keep working, and a command Teslemetry refused for lack of credits no longer holds the car's later charging commands while PowerSync waits for a confirmation that can never come.

## Learn from my trips shows real daily use

The **Suggested from this car's trips** card could show a daily use far below what the car really uses (for example 3.5% for a car using about 20% a day). Each short trip was counted as a separate day, and a departure after the car reported no location overnight was missed. Trips that start on the same day are now added together, and overnight departures count from the level the car actually left with. The suggested target still adds a 15% reserve to the higher daily use and never goes below the car's minimum (50% for Tesla).

Update through HACS and restart Home Assistant.
