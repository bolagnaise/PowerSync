<!-- release: v2.12.2175 -->

## Tesla Fleet is used before Teslemetry when the car is asleep

- If a Tesla BLE command fails and the car is asleep, PowerSync now uses Home Assistant's Tesla Fleet integration before Teslemetry. Before, Tesla Fleet showed "unknown" while the car slept, so PowerSync went straight to Teslemetry and spent credits, or failed once the credits ran out.
- After waking the car, PowerSync asks Tesla Fleet to refresh the charge-current reading and waits up to 20 seconds for it. Before, it refused the change because the reading was still "unavailable".
- If the Tesla Fleet integration isn't loaded (for example, it needs you to sign in again), Teslemetry is still used.

Update through HACS and restart Home Assistant.
