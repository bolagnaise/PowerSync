<!-- release: v2.12.2106 -->

## Geely cars are now supported

PowerSync now reads Geely cars through the community [Geely Connect](https://github.com/YossiKon/geely-connect) integration, the same way it reads BYD cars. Install Geely Connect from HACS and sign in there. PowerSync never sees your Geely login.

Each Geely car appears under **EV Charging** with its battery level, plug and charging state, range, time to full and charging power. If you set a usable battery capacity in Geely Connect, PowerSync uses it. You can also set a capacity override in the EV Charging dashboard.

Geely's cloud can't set the charging current or charge limit, so your charger does the controlling (OCPP, Zaptec, Sigenergy or a generic charger). Pick the car's battery sensor as the charger's EV battery SoC sensor, or add the car as a shared-charger vehicle. See the "Geely cars" section of the EV charging docs.

### Also fixed for BYD
- The first capacity override for a newly discovered BYD now saves.
- Clearing a capacity override goes back to the car's own capacity instead of the default estimate.
- Saving BYD capacity no longer stops Solar Surplus from using your entry-configured charger.
