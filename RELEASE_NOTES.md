<!-- release: v2.12.2036 -->

## Powerwall: battery output requests keep the time limit you asked for

A `dispatch_battery_power` request that had to wait behind another battery command used to start its full duration only once it got its turn. A 16-second request that waited 12 seconds could still run until 28 seconds after it was sent. The time limit now starts when PowerSync receives the request, so time spent waiting comes out of it.

If the whole window passes while the request is waiting, PowerSync refuses it (`battery_output_expired_while_queued`) and sends nothing to the Powerwall. Retrying with the same request ID returns the same refusal. A request with too little time left is still refused before any command is sent, as before. Update through HACS and restart Home Assistant.
