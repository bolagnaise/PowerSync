<!-- release: v2.12.2180 -->

## Local V1R no longer repeats the same battery command every 10 seconds

- **Change in behaviour (Tesla Local V1R):** during a charge or export, PowerSync still checks your Powerwall every 10 seconds, but only sends a new command when the power needs to change, an import or export limit needs it, the battery stops following the command, or the command is about to run out. A steady session now sends about one command every 80 seconds instead of six a minute.
- Each command now lasts 2 minutes instead of 30 seconds. If Home Assistant or its network drops out during a V1R session, the battery stops by itself within about 2 minutes.
- If the gateway stops answering, PowerSync keeps trying to release the battery for as long as its last command could still be running.
- On Powerwall firmware 27.2 and later, Local V1R control is only for optimiser subscribers, because of changes in Tesla's firmware.

Update through HACS and restart Home Assistant.
