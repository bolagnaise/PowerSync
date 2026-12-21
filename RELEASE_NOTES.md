<!-- release: v2.12.2173 -->

## Tesla charging starts reliably after the car wakes over BLE

- After waking a car over BLE, PowerSync now waits for the car's first reading before it sets the charge rate. Before, the charge-rate step could be refused straight after a wake, fall back to a cloud provider, and fail there too (for example with no Teslemetry credits left), so a planned overnight charge never started.
- When the BLE bridge reports a car asleep over a live connection, PowerSync releases that car's leftover import reservation, because a sleeping car can't be drawing power. Before, a reservation from a session that had already ended could stay in place for days and stop the other car from starting.

Update through HACS and restart Home Assistant.
