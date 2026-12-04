<!-- release: v2.12.1969 -->

## Controlled Calibration no longer buys peak-price power to refill

Controlled Calibration picks its refill time while the battery is still draining, assuming the battery will start charging from solar at the planned time. If that charging didn't happen, for example because the solar went to the house or the car, the planned "full by" time still acted as a deadline. The optimiser then bought grid power at full price before a cheaper or free window to meet it. The refill is now planned again on every optimisation run from the battery's actual level, using the cheapest remaining solar and grid energy in the forecast. If the forecast can't fill the battery cheaply, the refill waits instead of buying power at any price.

Update through HACS and restart Home Assistant.
