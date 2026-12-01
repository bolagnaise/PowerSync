<!-- release: v2.12.1926 -->

## Two cars on Solar Surplus: no more trickle charging

When two cars were on Solar Surplus, the surplus was split between them even if one couldn't charge. A car whose charger had no power, or whose commands were on hold, still took half, so the other car could be held at 1 A while solar was going to waste. A short surplus could also be split into two charges too small to be worth it.

- Only a car that can take power now shares the surplus. A car reading No Power or Disconnected, or with its Tesla commands on hold, is left out. If it is still drawing, its draw stays reserved.
- With **Even**, when the surplus can't give each car at least 6 A, it goes to the cars in priority order instead. The next car only gets a share when the remainder meets its minimum. Splitting again needs about 10% more than the cars' combined minimums, so the cars don't swap back and forth.

## Tesla BLE: fewer commands left unconfirmed

- When the car accepts a lower charge rate in two steps (for example it reports 5 A first when asked for 1 A), PowerSync now counts the change as received and keeps the rate the car reports. Before, it was recorded as unconfirmed, and the car's charging commands were held until recovery cleared it.
- An automated stop is no longer sent when the car's own BLE bridge has just read it Stopped, Complete or Disconnected at 0 kW. Stops sent to a car that wasn't charging used to come back unconfirmed and hold its commands. A car reading No Power still gets the stop, because it can start charging again when the charger's power returns.

Update through HACS and restart Home Assistant.
