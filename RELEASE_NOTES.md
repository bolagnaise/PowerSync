<!-- release: v2.12.2260 -->

## Tesla Bluetooth: Stop now reaches a car that has no cloud integration

With **Tesla control method** set to **Both**, a Bluetooth command on hold sent every later Stop to the car's cloud integration. The same could happen when a charging session was still waiting to be cleaned up after the bridge pairing changed. If the car only has an ESPHome Bluetooth bridge, no Stop was sent, the log showed "Could not find Tesla charge switch entity", and new charging starts could be refused.

PowerSync now sends that Stop to the car's own bridge. It still reports the car as stopped only when the bridge confirms it. A Stop that can use a cloud charge switch still does.

If your car has no Tesla Fleet or Teslemetry integration, **Tesla BLE (ESPHome)** is the best control method to choose. Update through HACS and restart Home Assistant.
