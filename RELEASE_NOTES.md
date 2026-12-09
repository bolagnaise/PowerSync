<!-- release: v2.12.2055 -->

## Powerwall local export restarts sooner after a gateway reading gap

With local Powerwall control (V1R), an optimiser export could stop for up to five minutes when the gateway returned two incomplete or failed readings in a row. PowerSync still stops the export when that happens, but now plans again about 15 seconds later instead of waiting for the next five-minute check. The export restarts only if a fresh, complete reading passes every normal safety check.

Manual exports are not restarted automatically. Update through HACS and restart Home Assistant.
