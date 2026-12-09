<!-- release: v2.12.2061 -->

## Solar Surplus cars now show on the optimiser plan

A plugged-in car charging in **Solar Surplus** mode (without a Smart Schedule) was not part of the optimiser's plan, so the graph showed no EV charging and the battery plan assumed that solar would be exported or stored. The optimiser now forecasts these cars from the solar and home-load forecast, using the same rules as live charging: solar only, the Solar Surplus battery minimum (or the parallel-charging reserve), your charger's current limits, and one car at a time unless parallel charging is on.

The car's expected charging appears on the plan graph, and the battery plan leaves that solar for the car. This is a forecast only: it never buys grid energy for the car and does not change how Solar Surplus starts or stops charging. Update through HACS and restart Home Assistant.
