<!-- release: v2.12.2161 -->

## Tesla charging hold now clears after changing Tesla settings

If PowerSync couldn't confirm a Fleet or Teslemetry command and you later changed the EV provider, Tesla BLE bridge prefix or Tesla BLE VIN mapping, the car could stay blocked from new charging indefinitely. The automatic recovery stopped checking the car after the settings change. It now keeps checking the car's own Fleet or Teslemetry reports and clears the hold once the car reports it isn't charging.

PowerSync still refuses if the car's charging entity itself was replaced. The hold clears once the car is awake and reporting. Update through HACS and restart Home Assistant.
