<!-- release: v2.12.2105 -->

## Powerwall firmware 27.2: battery control through Tesla's cloud for subscribers

Powerwall firmware 27.2.0 refuses PowerSync's local battery commands ("operation 1770 not granted"). Until now PowerSync then fell back to Tariff, which can't hold an exact charge or export power.

With an optimiser subscription, PowerSync now sends the same signed battery command through Tesla's cloud when the gateway refuses it locally. You keep exact-watt charging and export on 27.2.0. Commands through Tesla's cloud renew every 30 seconds instead of every 10.

This needs **Remote Service Access** turned on in the Tesla app: open your Powerwall, then **Settings > Manage Access**. If it's off, Home Assistant shows a Repairs notice saying so, PowerSync uses Tariff, and it tries again every hour.

Without a subscription nothing changes: PowerSync uses Tariff while the gateway refuses local commands.

Update through HACS and restart Home Assistant.
