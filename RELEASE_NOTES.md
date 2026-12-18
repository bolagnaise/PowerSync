<!-- release: v2.12.2142 -->

## Tesla EV starts no longer fail on a stale "disconnected" reading

On sites that use Tesla Fleet together with a Tesla BLE bridge, Tesla Fleet keeps a car's last charging state while it is not being polled, for example after a Home Assistant restart. Starting a charge, such as Solar Only, could then fail with "Vehicle is not plugged in" even though the car's own BLE bridge showed it plugged in.

PowerSync now checks the BLE bridge assigned to that car before relying on the Fleet "disconnected" state. A bridge assigned to a different car is never used. Update through HACS and restart Home Assistant.
