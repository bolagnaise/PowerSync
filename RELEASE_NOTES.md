<!-- release: v2.12.1895 -->
## Tesla Bluetooth starts no longer miss the car's reply

Before PowerSync sends a Bluetooth command, it asks the bridge for a fresh reading from the car. The bridge stamps that reply to the whole second, so a reply that arrived within a second of the request could look older than the request. The command was then refused with "force-data-update produced no fresh charge telemetry", and Smart Schedule could miss its planned charging window. The car's reply now counts.

## Blocked Tesla Bluetooth starts now say why

When a Bluetooth Start is withheld before it reaches the car (for example, because site charging admission refused it), the Home Assistant log now gives the reason instead of only "physical start failed".
