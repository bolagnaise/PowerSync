<!-- release: v2.12.1879 -->

## Controlled Calibration for Tesla Powerwall

When a Powerwall asks to recalibrate (the gateway raises **CalibrationRequested**), Tesla normally runs its own deep discharge and recharge at a time it picks, which can land in a cheap or free import window and refill at peak prices. The new **Controlled Calibration** switch lets the optimizer plan that cycle instead. It drains the battery to 10% before the cheapest refill window in the forecast, charges it to 100% in that window, then holds it full for an hour.

The drain never goes below your hardware backup reserve, and your existing export, grid-charging, price-cap and blackout settings still apply. If those settings make 10% or 100% unreachable, the plan gets as close as it can. The cycle only runs while a gateway paired on your local network reports the request. It stops as soon as Tesla starts its own calibration or the request clears. The switch's attributes show the current phase and the planned refill window.

The switch is off by default. Turn on **Controlled Calibration** under the optimizer's settings after updating through HACS and restarting Home Assistant.
