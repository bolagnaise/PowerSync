<!-- release: v2.12.2095 -->

## Powerwall: local control stays off until the firmware changes, with a Switch to Automatic button

Powerwall firmware 27.2.0 refuses PowerSync's local battery commands, and re-pairing does not change that. v2.12.2091 retried once a day. PowerSync now stops sending local battery commands until the Powerwall's firmware changes. If the firmware version can't be read, it waits 24 hours as before. The hold is kept across Home Assistant restarts. A gateway that reports the command as not implemented is handled the same way.

While local control is refused, requests that need exact watts, such as a fixed battery output or a set charge or export power, stop straight away with a clear reason. They aren't switched to Tariff, because a full-rate Tariff charge could exceed a grid-import limit. The optimiser on Automatic or Tariff keeps working through Tariff.

If Preferred battery control is set to Local V1R, the Repairs notice now has a fix that switches it to Automatic in one step. Update through HACS and restart Home Assistant.
