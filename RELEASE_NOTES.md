<!-- release: v2.12.2155 -->

## Tesla Quick EV clean-up no longer renews the "EV stop needs attention" hold after each restart

When a Quick EV session ended while the car's charging commands were held for recovery, PowerSync re-sent its clean-up Stop after every Home Assistant restart. A stock Tesla BLE bridge cannot confirm a Stop when the car was already stopped, so each new Stop was recorded as uncertain, raised "EV stop needs attention" again, and extended the hold that blocks new Solar Only and Quick EV starts.

PowerSync now sends that clean-up Stop once and waits for recovery to settle it instead of adding another uncertain Stop. If the car is seen charging, it still sends a Stop. Update through HACS and restart Home Assistant, then run the EV transport recovery action once if a hold is already showing.
