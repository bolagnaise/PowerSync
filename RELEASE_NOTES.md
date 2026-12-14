<!-- release: v2.12.2110 -->

## Profit Max: solar goes to the grid during a price spike, even when the load forecast is wrong

**With Profit Max on, PowerSync could store solar in the battery during a feed-in price spike.** This happened when the load forecast for the current five minutes expected the house to use most of the solar, even though the house was actually using much less. The optimiser then saw no surplus to export.

For the current interval, Profit Max now uses the measured solar surplus (solar minus house load, excluding the car) when it is larger than forecast. That surplus is exported when doing so pays more than refilling the battery later. Planned EV charging and planned solar production stops are left as they were.

Update through HACS, restart Home Assistant, and refresh the dashboard.
