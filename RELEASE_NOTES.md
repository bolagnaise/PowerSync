<!-- release: v2.12.1948 -->

## Controlled Calibration: refill from solar and cheap windows, not straight from the grid

When the battery was already drained and Controlled Calibration had no refill window planned (for example right after a Home Assistant restart), it planned to fill the battery as fast as possible. On one site that meant importing at full charge rate from the grid at night instead of waiting for solar and a free or cheap midday window.

PowerSync now picks the cheapest window to refill in. It values solar charging at the export price you'd give up and grid charging at the import price. If nothing in the forecast is cheaper, it still refills as soon as possible. The calibration cycle, including its planned refill window, is now saved and restored across Home Assistant restarts while Controlled Calibration stays on.

Update through HACS and restart Home Assistant. If you turned Controlled Calibration off to stop an unwanted grid charge, you can turn it back on after updating.
