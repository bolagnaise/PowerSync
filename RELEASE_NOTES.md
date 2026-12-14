<!-- release: v2.12.2108 -->

## Powerwall firmware 27.2: PowerSync turns Remote Service Access on for you

**Local V1R battery control on Powerwall firmware 27.2 and later is now for optimiser subscribers only.** This is because of Tesla's firmware change, not a PowerSync decision. From 27.2 the gateway refuses PowerSync's local battery commands ("operation 1770 not granted"). It only accepts them through Tesla's cloud, and only while Remote Service Access is on. PowerSync's cloud route needs an optimiser subscription. Firmware before 27.2 is unchanged: local V1R control still works there without a subscription.

Until now subscribers on 27.2 had to turn Remote Service Access on themselves in the Tesla app. PowerSync now does it automatically:

- Before it first controls the battery through Tesla's cloud, PowerSync opens a 30-minute Remote Service Access window, signed with your existing paired key. It renews the window while control continues and turns it off again once the battery is handed back.
- If you turned Remote Service Access on yourself in the Tesla app, PowerSync uses your window and never turns it off.
- The Repairs notice asking you to turn on Remote Service Access now only appears if your Powerwall refuses PowerSync's request. Until then PowerSync uses Tariff, as before.

Without a subscription on 27.2, PowerSync keeps using Tariff while the gateway refuses local commands.

Update through HACS and restart Home Assistant.
