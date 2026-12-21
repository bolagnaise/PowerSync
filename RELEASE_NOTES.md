<!-- release: v2.12.2168 -->

## No Teslemetry reads while a Tesla is on its BLE bridge

After the BLE-first changes in v2.12.2166, every command for a Tesla with a BLE bridge went over BLE, but PowerSync could still ask Teslemetry for a live reading of the car about every five minutes while it charged. Each of those reads uses a Teslemetry credit.

- While the car's BLE bridge is connected, PowerSync makes no live Teslemetry read for that car. The bridge reports the car itself.
- Home Assistant's Tesla Fleet integration is still read as before.
- If the bridge is unavailable, or a command had to fall back to the cloud, the cloud reading is used as before.

Update through HACS and restart Home Assistant.
