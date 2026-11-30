<!-- release: v2.12.1910 -->

## Tesla Bluetooth starts work without a cloud reading

With Tesla control set to Both, Smart Schedule and Boost could still refuse to start a car over Bluetooth with "no fresh charge-current reading". Many Tesla BLE bridges report charge power with a timestamp but not charge current, so PowerSync could not confirm from the bridge that the car was drawing nothing. It asked Teslemetry or Fleet instead, and the start failed whenever that request failed, for example with Teslemetry out of credits or the car offline to Tesla's servers. A timestamped 0 kW reading from the car's own bridge now counts as zero draw, so Bluetooth starts no longer depend on the cloud.

Update through HACS and restart Home Assistant.
