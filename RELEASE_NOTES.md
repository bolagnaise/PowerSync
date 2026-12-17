<!-- release: v2.12.2132 -->

## Chargers share one circuit, now on the PowerSync dashboard

The **Chargers share one circuit** switch from the mobile app is now on the EV Charging card of the PowerSync dashboard in Home Assistant, with the same wording and layout. Turn it on when your car chargers are wired to one circuit, then set the **Circuit limit** to the breaker or load-sharing limit, whichever is lower. PowerSync keeps the cars' combined current under it and splits it between them.

Each change is saved straight away and confirmed by Home Assistant. Update through HACS and restart Home Assistant.
