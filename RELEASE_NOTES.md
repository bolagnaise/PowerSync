<!-- release: v2.12.1885 -->

## Enphase keeps your gateway's power limiting switched off

If you set Power Production Limiting to "Disable Existing Settings" on your Enphase IQ Gateway, PowerSync's regular check turned it back on within a few minutes. It rewrote the export limit, the relay table and the reference capacity, even when PowerSync wasn't limiting your solar.

PowerSync now leaves a gateway limit that you switched off alone when it isn't holding a limit of its own. It still releases its own curtailment normally. Update through HACS and restart Home Assistant.
