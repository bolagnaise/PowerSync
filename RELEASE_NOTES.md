<!-- release: v2.12.2185 -->

## See why a held Tesla Bluetooth command can't be recovered

If recovering held charging commands on a Tesla Bluetooth bridge failed with `non_stop_or_unproven_history`, PowerSync didn't say what was wrong.

The **Inspect BLE recovery status** action (`power_sync.get_ble_recovery_status`) now lists `binding_blockers` for each held command. It shows, for example, that the bridge was added again in ESPHome, that its charger control was renamed, or that the EV provider setting changed. The [recovery guide](https://github.com/bolagnaise/PowerSync/blob/main/docs/ev-command-recovery.md#ble-recovery-blockers) explains each value.

This only adds information. It does not release a held command or change the recovery checks. Update through HACS and restart Home Assistant.
