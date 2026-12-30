<!-- release: v2.12.2254 -->

## Powerwall: one odd reading no longer interrupts a charge

This affects Powerwalls with **Preferred battery control** set to **Automatic**.

Now and then, one gateway reading has battery and grid figures from slightly different moments, so they don't add up. If that happened just as PowerSync checked its plan, it switched a running charge from Local V1R to Tariff. The charge stopped, and the Powerwall could run the house for about a minute.

PowerSync now ignores a reading like that and keeps the control method it was already using, for up to 10 minutes. It still switches to Tariff if readings stop arriving, the grid is lost or the gateway fails.

Update through HACS and restart Home Assistant. There are no settings to change.
