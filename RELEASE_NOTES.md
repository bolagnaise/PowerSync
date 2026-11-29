<!-- release: v2.12.1890 -->

## Tesla BLE readings release the EV headroom reservation sooner

After PowerSync stopped a Tesla, or the car stopped at its own limit, the EV headroom reservation could keep refusing Powerwall grid force charge for many minutes. Release needed a fresh Teslemetry or Fleet API report aligned with a Powerwall reading, and a stopped or unplugged car reports to the cloud rarely. Often only **Recover EV charging headroom** cleared it.

With a VIN-mapped Tesla BLE bridge (EV provider **Tesla BLE** or **Both**) that publishes charging-freshness receipts, the bridge's own readings now release it:

- Unplugged: two fresh `Disconnected` receipts after PowerSync's last command release the reservation. An unplugged car can't draw power.
- Stopped or Complete: also needs a receipted 0 A or 0 W reading from the bridge.

Any nonzero draw reading, an active charging owner, or an unresolved Tesla command keeps the reservation as before. The log shows `EV headroom reservation released for ...XXXX: fresh Tesla BLE readings confirm the car is unplugged` (or `stopped`). Setups without a paired bridge behave as before. Update through HACS and restart Home Assistant.
