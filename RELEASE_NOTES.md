<!-- release: v2.12.2232 -->

## Control your Tesla through the ha-tesla-ble integration

PowerSync can now read and control a Tesla through [yoziru/ha-tesla-ble](https://github.com/yoziru/ha-tesla-ble), which uses Home Assistant's own Bluetooth adapter or Bluetooth proxies. You no longer need an ESPHome bridge for local control.

To use it, set up your car in ha-tesla-ble, then choose **Tesla BLE (ha-tesla-ble integration)** as the Tesla control method in PowerSync. This method has no cloud fallback.

**If you already use Both:** PowerSync now tries an ESPHome bridge first, then ha-tesla-ble, then Teslemetry Bluetooth, then your cloud integration. If ha-tesla-ble is installed with your car in it, PowerSync starts using it after this update.

Starting, stopping, changing amps and solar charging have been tested on a real car. Setting the charge limit, driving out of Bluetooth range and back, and **Both** have only been tested in software so far, so please report anything odd in Discord.

Setup steps are in the [Tesla BLE guide](https://github.com/bolagnaise/PowerSync/blob/main/docs/tesla-ble.md#ha-tesla-ble). Update through HACS and restart Home Assistant.
