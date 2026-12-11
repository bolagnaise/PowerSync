<!-- release: v2.12.2070 -->

## Powerwall Tariff exports no longer stop and restart every few minutes

On Automatic or Tariff control, an optimizer export sent through a Tesla tariff could stop as soon as one new plan preferred self-consumption, then start again five minutes later. Each restart cost several minutes of ramp-up, so evening exports lost a large share of their time.

A confirmed optimizer export on the Tariff route now keeps the existing 20-minute minimum hold, as Tariff exports did before. It still stops straight away when the export window ends, the price is no longer worth exporting, the battery would reach its reserve, a demand window or export block applies, or you take manual control. Exports at low battery and Local V1R commands still follow each new plan immediately.

Update through HACS and restart Home Assistant.
