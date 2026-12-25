<!-- release: v2.12.2210 -->

## Clear stuck Bluetooth Stops after re-flashing your Tesla bridge

If you re-flashed your Tesla Bluetooth bridge while PowerSync was still holding unconfirmed Stop commands, those Stops kept blocking Bluetooth charging control and couldn't be cleared. You can now clear them all in one go, without a backup.

As the Home Assistant owner, open **Developer tools → Actions**, choose **PowerSync: Recover a Stop on a re-added ESPHome bridge**, and set the step to **recover_reflashed**. PowerSync checks it is the same board by its hardware address, restarts the bridge, and clears the Stops only after fresh readings show the car isn't charging. **PowerSync: Inspect BLE recovery status** tells you when this step applies.

This covers Stop commands only, on bridges running the PowerSync companion firmware, which the web installer includes. The steps are in the [recovery guide](https://github.com/bolagnaise/PowerSync/blob/main/docs/ev-command-recovery.md#reflashed-bridge-stops).

Update through HACS and restart Home Assistant.
