<!-- release: v2.12.2083 -->
## Localvolts: faster spike response and a full price forecast

For Localvolts customers:

- **Spikes are acted on straight away.** Localvolts publishes each 5-minute price a few seconds after the interval starts. The optimizer now re-plans as soon as it arrives, so a wholesale spike is acted on during the interval it happens, not the one after.
- **24-hour forecast.** PowerSync now asks Localvolts for the next 24 hours of prices, so the optimizer plans against Localvolts' own forecast.
- **Tariff sync runs for Localvolts.** The settled-price tariff sync no longer skips Localvolts sites, and ending a Tesla force charge or discharge re-syncs live Localvolts prices instead of restoring an old saved tariff.
- **Clearer setup errors.** A wrong API key or an NMI that isn't on your Localvolts account now shows a clear message, and error replies from Localvolts are no longer read as prices.

Also for Amber and Flow Power: the EV price recommendation now reads export earnings the right way round, so a high export price recommends exporting.

Update through HACS and restart Home Assistant.
