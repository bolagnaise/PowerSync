<!-- release: v2.12.2215 -->

## Solar Surplus can use more of the hidden solar while Tesla export is set to never

When the export rule is never and the Powerwall is full, the grid reads zero however much solar is spare. Solar Surplus could start the car, but it usually stayed near its minimum charge rate.

A new setting, Raise the car's rate while export is blocked, lets PowerSync look for that solar. It raises the car by 1 A at a time, checks a fresh reading, and steps back if the grid or the home battery starts supplying the car. After stepping back it waits 20 minutes before trying a higher rate. PowerSync Cloud already works this way.

The setting is off by default. To use it, open Automatic solar charging on the PowerSync dashboard, turn it on and save. The checks can use a little grid or battery energy, and going from a low rate to a high one can take around half an hour. It raises the rate only while one car is charging.

This applies to Tesla Powerwall homes using Solar Surplus charging. Update through HACS and restart Home Assistant.
