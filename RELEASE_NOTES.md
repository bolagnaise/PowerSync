<!-- release: v2.12.2160 -->

## Tesla charging hold now clears after a Fleet command and Bluetooth stops

If PowerSync couldn't confirm a Fleet or Teslemetry command and some Bluetooth (BLE) commands for the same car, the car could stay blocked from new charging indefinitely. The automatic recovery skipped that combination, and the manual Bluetooth recovery only works with specific reviewed bridge firmware. PowerSync now clears the Bluetooth commands once the car or a fresh vehicle report shows their result, and then clears the Fleet command as it normally would.

This needs a fresh vehicle report, so the hold clears once the car is awake and reporting. No settings change is needed. Update through HACS and restart Home Assistant.
