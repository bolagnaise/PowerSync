# Configuration

Open **Settings > Devices & services > PowerSync > Configure**. Home Assistant shows connection and provider actions that apply to your setup. For a new installation, start with [Installation](Installation).

| Menu entry | What to configure |
| --- | --- |
| [Electricity pricing & provider](Electricity-Providers) | Provider, account, rates and plan |
| [Provider portal login](Provider-GloBird#provider-portal-login) | GloBird portal and billing data |
| [Smart Optimization](Optimization-Settings) | Mode, goals, reserves, inputs, limits and dispatch |
| [EV charging](EV-Smart-Charging) | Vehicles, chargers and charging modes |
| [EV load management](EV-Load-Management) | Site and per-phase current limits |
| [Change battery / control method](Connection-Methods#changing-battery-or-connection) | Battery brand or control backend |
| [Battery connection method & sensors](Connection-Methods) | Direct, companion-integration or monitoring route and source entities |
| [Amber Smart Shift connection and control owner](#amber-smart-shift-connection-and-control-owner) | Native Amber account, site and control permissions |
| Selected battery connection | Device, API or companion settings in the [battery directory](Battery-System-Setup) |
| [HA optimiser access](HA-Optimiser-Access) | Pair this server, refresh access or resume when requested |
| [Advanced settings](#advanced-settings) | Specialist and optional features |

The selected battery entry is **Tesla API connection**, **Sigenergy connection**, **Sungrow Modbus connection**, **FoxESS connection**, **GoodWe connection**, **AlphaESS connection**, **ESY Sunhome connection**, **Solax connection**, **Solplanet connection**, **SAJ H2 connection**, **Fronius GEN24 storage connection**, **Neovolt connection**, **SolarEdge connection**, **Anker Solix connection** or **Custom external controller**. See [Solplanet battery](Battery-Solplanet) for its settings.

## Advanced settings

| Menu entry | Reference |
| --- | --- |
| Display currency | [Currency labels in connected clients](General-Settings) |
| Network export limits / Flexible Exports | [Network envelope monitoring](Network-Export-Limits) |
| AC inverter curtailment | [Separate AC inverter](AC-Inverter-Curtailment) |
| Curtailment settings | [Solar curtailment permissions and thresholds](Curtailment) |
| Additional solar accounting | [Include a separate array](Additional-Solar-Accounting) |
| Demand charge tracking | [Peak demand and billing](Demand-Charges) |
| Weather & solar forecast | [Forecast sources](Weather-and-Solar-Forecasts) |
| PowerSync auto-update | [Schedule HACS updates and restart](Updates-and-Maintenance) |
| PowerSync Cloud energy-flow reporter | [Report readings to Cloud](Cloud-Energy-Flow-Reporter) |
| Sungrow history relink | [Review and migrate Sungrow history](Sungrow-History-Relink) |

Use **Back to PowerSync settings** to return to the main menu.

## Before changing settings

Most options save when you submit their section. Saving a connection normally reloads the integration. Many optimizer settings apply immediately. Structural changes or a failed live apply can trigger a reload.

Before switching battery brands or saving an installation with existing grid-charge blackout windows, review [configuration limitations](Known-Limitations). After saving a control setting, verify device readback and measured power.

## Amber Smart Shift connection and control owner

This entry appears for the Amber Smart Shift battery route. Use it to select the account and site, choose the control owner and set the permission to enable Smart Shift. [Amber Smart Shift](Amber-Smart-Shift)
