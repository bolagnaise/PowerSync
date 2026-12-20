<!-- release: v2.12.2157 -->

## Tesla EV transport recovery now says why it could not run

When the `power_sync.recover_ev_transport` action could not start, it returned `success: false` with no reason. That left no way to tell which prerequisite was missing.

The action now returns an `error` naming the check that stopped it, and logs the same reason as a warning. Examples: a missing bridge entity, unsupported BLE bridge firmware, the bridge's BLE connection switch being off, no Tesla Fleet or Teslemetry source for the car, or no uncertain commands recorded on that bridge. If the recovery cycle itself fails, the error includes the recorded failure step. Recovery checks and actions are unchanged. Update through HACS and restart Home Assistant.
