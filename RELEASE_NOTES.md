<!-- release: v2.12.2027 -->

## Teslas no longer stuck at 5 A when their entities have no car name

If Home Assistant named your Tesla's entities without the car's name (for example `number.charge_current`), PowerSync couldn't read the charger's limit and held the car at 5 A, even with plenty of spare solar. It now reads the limit and uses the available power, up to your configured maximum.

Update through HACS and restart Home Assistant.
