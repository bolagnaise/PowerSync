<!-- release: v2.12.2024 -->

## Home battery fills in the cheap window while cars charge

With No Idle on and a car charging from the grid on Smart Schedule, the optimiser could let the home battery drain into the car during cheap hours. It then had too little time to refill before the evening peak. It now charges the battery alongside the car when prices are equal.

## Steadier plans

When the optimiser can't settle on a single plan, it now keeps the cheapest one it found. Before, it used the last one it tried, which could be much worse and change every five minutes.

Update through HACS and restart Home Assistant.
