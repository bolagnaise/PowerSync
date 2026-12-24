<div align="center">
  <img src="https://raw.githubusercontent.com/bolagnaise/PowerSync/main/logo-circle.png" alt="PowerSync Logo" width="180"/>

  # PowerSync

  Intelligent battery energy management for Home Assistant. Automatically optimize your battery system with dynamic electricity pricing to minimize costs and maximize savings.

  [![Sponsor](https://img.shields.io/badge/Sponsor-❤-ea4aaa?logo=github)](https://github.com/sponsors/Bolagnaise)
  [![Discord](https://img.shields.io/badge/Discord-Join%20Community-5865F2?logo=discord&logoColor=white)](https://discord.gg/eaWDWxEWE3)
  [![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)

  <a href="https://apps.apple.com/app/id6757113313"><img src="https://img.shields.io/badge/iOS-App_Store-blue?logo=apple&logoColor=white" alt="iOS App Store"></a>
  <a href="https://play.google.com/store/apps/details?id=com.powersync.mobile"><img src="https://img.shields.io/badge/Android-Google%20Play-3DDC84?logo=android&logoColor=white" alt="Android Google Play"></a>

</div>

> **Disclaimer:** This is an unofficial integration and is not affiliated with or endorsed by Tesla, Sigenergy, Sungrow, FoxESS, GoodWe, AlphaESS, ESY Sunhome, Solax, SAJ, Fronius, SolarEdge, Neovolt, Bytewatt, Anker, Amber Electric, Localvolts, Flow Power, AGL, GloBird, CovaU, SA Power Networks, Octopus Energy, EPEX/ENTSO-E, or AEMO. Use at your own risk.

> [!WARNING]
> **The built-in optimizer is actively under development.** You should expect occasional bugs and schedules that don't behave as expected — particularly on unusual tariffs, battery configurations, or edge cases. If you see something odd, please report it on [Discord](https://discord.gg/eaWDWxEWE3) with your tariff details and the action plan it generated.

---

## Supported Systems

### Independent DC Solar Curtailment

Battery export curtailment controls the battery/Tesla export path. Sigenergy,
AlphaESS, and SolarEdge installations can instead enable their own DC solar
curtailment option, which operates when battery dispatch is disabled. In
Monitoring Mode, DC writes remain blocked unless **Allow curtailment control in
Monitoring Mode** is explicitly enabled.

### Battery Systems

| System | Connection | Control |
|--------|-----------|---------|
| **Tesla Powerwall** | PowerSync.cc, Fleet API, or Teslemetry | TOU tariff sync, force charge/discharge, export rules, **off-grid/reconnect** |
| **FoxESS** (H1, H3, H3-Pro, H3 Smart, KH + OEM rebrands; PQ1) | Modbus TCP or RS485 | Work mode, force charge/discharge, backup reserve (PQ1: force charge/discharge and IDLE hold via remote power; mode and reserve set in the FoxESS app) |
| **Sigenergy** | Cloud API + Modbus TCP | Remote EMS control, force charge/discharge, DC solar curtailment. Smart Optimization requires Remote EMS with Sigenergy AI/native optimisation disabled; see [Sigenergy setup](https://github.com/bolagnaise/PowerSync/wiki/Battery-Sigenergy) |
| **Solax Hybrid** (X1/X3, Gen4/Gen5/Gen6, AC Retro-Fit) | Via [Solax Modbus](https://github.com/wills106/homeassistant-solax-modbus) integration (HACS) | LP optimizer, force charge/discharge, backup reserve, export control |
| **GoodWe** (ET, EH, BT, BH, ES, EM, BP; compatible ESA/EHA) | UDP direct control, TCP local, or the existing GoodWe Experimental HA connection for LAN/Kit-20 | Force charge/discharge, Hold SoC, backup reserve, export limiting and opt-in BuyPower load following on supported shared EMS connections, with register verification and restart recovery. Capabilities depend on the model and firmware; see [GoodWe setup](https://github.com/bolagnaise/PowerSync/wiki/Battery-GoodWe) |
| **Sungrow SH-series** | Modbus TCP, or a supported companion integration for monitoring | Force charge/discharge, rate limiting and export control on supported direct routes. See [Sungrow setup](https://github.com/bolagnaise/PowerSync/wiki/Battery-Sungrow) for connection capabilities and retired dual-inverter settings |
| **AlphaESS** (SMILE5, SMILE-Hi5/Hi10, SMILE-B3, SMILE-T10, SMILE-G3, Storion-T30) | Modbus TCP + optional Cloud API, or Cloud-only monitoring | Force charge/discharge, dispatch SOC targeting, and DC solar curtailment over Modbus; telemetry/planning only in Cloud-only mode |
| **ESY Sunhome** (HM series) | Via [ESY Sunhome](https://github.com/branko-lazarevic/esysunhome) companion integration (HACS) | LP optimizer, AEMO spike export, Saving Sessions (mode-only control) |
| **SAJ H2 / HS2** | Via [SAJ H2 Modbus](https://github.com/stanus74/home-assistant-saj-h2-modbus) companion integration (HACS) | LP optimizer, force charge/discharge, AEMO spike export (no backup reserve write) |
| **Fronius GEN24 storage** (BYD Battery-Box / Reserva) | Via [Fronius Modbus](https://github.com/callifo/fronius_modbus) companion integration (HACS) | LP optimizer, force charge/discharge, hold SOC, restore normal, backup reserve |
| **Neovolt / Bytewatt** | Via [Neovolt Modbus](https://github.com/pvandenh/NeovoltBattery_ModbusPlugin) companion integration (HACS) | LP optimizer, force charge/discharge, backup reserve |
| **Solplanet** | Requires the [Solplanet Home Assistant integration by calvinbui](https://github.com/calvinbui/home-assistant-solplanet) | Force charge/discharge, hold, backup reserve and live telemetry; see [Solplanet setup](docs/battery-settings.md#solplanet-home-assistant-integration) |
| **SolarEdge Home Battery** | Via SolarEdge HA storage-control entities, plus Modbus TCP/entity fallback for inverter curtailment | Force charge/discharge, restore normal, backup reserve, Hold SOC, Smart Optimization dispatch, mobile controls, telemetry, live flow, usage stats, and active-power curtailment when the writable SolarEdge storage entities are exposed |
| **Anker Solix** | Direct local X1 Modbus TCP, official local Anker HA integration, or unofficial Anker cloud HA bridge | Telemetry, live flow, Smart Optimization, force charge/discharge and restore when direct Modbus or writable official HA controls are available. Unofficial cloud bridge can be monitoring-only |
| **Custom / external controller** | Existing Home Assistant entities for battery SOC, battery power, grid power, solar power, and home load | Planner-only Smart Optimization in monitoring mode. PowerSync exposes optimizer decisions and telemetry; your existing controller or automations keep ownership of hardware dispatch |

Each battery system has a **Connection method** setting. Choose either the
PowerSync-owned direct route or a supported Home Assistant battery integration.
Home Assistant-backed and monitoring-only methods reuse the selected upstream
config entry and do not open a second PowerSync hardware connection. PowerSync
validates the source when changing a connection profile, restores any active temporary battery
mode through the old route, and blocks the change if cleanup cannot be proven.
Changing battery brand is a separate flow that saves the selection before the
new connection form finishes; closing it does not guarantee rollback. Check
[connection methods](https://github.com/bolagnaise/PowerSync/wiki/Connection-Methods)
and [current limitations](https://github.com/bolagnaise/PowerSync/wiki/Known-Limitations)
before changing an existing installation.
The dashboard can show recommended or all discovered upstream battery, solar,
grid, load, energy, inverter, and diagnostic sensors without cloning them into
duplicate PowerSync entities.

### AC-Coupled Inverter Curtailment

Solar inverters that bypass the battery can be curtailed during negative feed-in prices:

| Inverter | Connection | Method |
|----------|-----------|--------|
| **Fronius** | SunSpec Modbus | WMaxLimPct power limiting |
| **Sungrow SG** | Modbus TCP | Percentage power limit |
| **Sungrow SH** | Modbus TCP | Export limit register |
| **Enphase** | IQ Gateway REST API | DPEL/DER export limit |
| **FoxESS** | Modbus TCP | Remote active power |
| **Huawei** | Smart Dongle Modbus | Feed grid power limit |
| **GoodWe** | Modbus TCP, or GoodWe Experimental HA entities for standalone MS | Export limit register/entity with verified restore |
| **Zeversolar** | HTTP API | Power limit percentage |
| **Solax** | Modbus TCP or HA entity | Export control user limit (reg 0x42) |
| **Sigenergy** | Modbus TCP | Grid export limit / DC curtailment |
| **AlphaESS** | Modbus TCP | MAX feed-into-grid percent (register 0x0800) |

### Electricity Providers

| Provider | Country | Pricing |
|----------|---------|---------|
| **Amber Electric** | Australia | Dynamic 5-min & 30-min pricing plus partial-day metered cost (API token required) |
| **Localvolts** | Australia | Real-time 5-min wholesale pricing (API key + Partner ID) |
| **Tesla Electric** | Australia | Dynamic Plan: fixed peak, off-peak and midday import rates, with exports at 90% of the live AEMO price. Prices and monitoring only: PowerSync never controls the battery on this plan. [Details](docs/electricity-providers.md#tesla-electric) |
| **Flow Power / AEMO** | Australia | Official Flow Power Web Data API or AEMO wholesale pricing |
| **AGL Battery Rewards** | Australia | Address-specific import tariff with configurable calendar seasons, daily 5pm-9pm evening feed-in rates, and off-peak feed-in rates |
| **Globird / AEMO VPP** | Australia | Retail tariff schedule + AEMO spike detection |
| **CovaU SolarMax** | Australia | Fixture-backed NSW, Queensland and South Australia stepped tariffs with measured daily free-import and premium-export quotas |
| **Octopus Energy** | UK | Dynamic 30-min (Agile, Go, Intelligent Go, Flux, Tracker). Reads from [BottlecapDave's integration](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) when installed |
| **EPEX Day-Ahead** | EU (DE, AT, BE, NL, DK, SE) | Native 15-min day-ahead pricing for Belgium; hourly aggregation elsewhere, with configurable surcharge & tax |
| **NZ TOU** | New Zealand | Static TOU (Octopus NZ, Electric Kiwi, Contact Energy, Custom) |

Localvolts polling starts 10 seconds after each five-minute boundary and
retries every 10 seconds until both valid current-interval prices arrive.
If the API remains unavailable, retries continue into the next interval;
other PowerSync operations may also request a refresh. This can produce up to
29 scheduled requests per five-minute interval when prices are delayed.

---

## Quick Start

Optional ongoing support and private offline testing require administrator
approval. Read [Diagnostics and privacy](docs/diagnostics-privacy.md) for what can
be accessed, how data is handled and how to revoke access.

1. **Install** via [HACS](#installation) (custom repository)
2. **Add Integration** — Settings > Devices & Services > Add Integration > "PowerSync"
3. **Pick your [electricity provider](https://github.com/bolagnaise/PowerSync/wiki/Electricity-Providers)** and complete its account, plan and [tariff periods](https://github.com/bolagnaise/PowerSync/wiki/Tariffs-and-Time-Periods) where required
4. **Choose your [battery and connection method](https://github.com/bolagnaise/PowerSync/wiki/Battery-System-Setup)** and follow the applicable optimizer, sensor and connection screens. **Custom / external controller** uses your existing Home Assistant telemetry and keeps hardware dispatch with your controller
5. **Verify fresh sensors and prices** using the [setup checks](https://github.com/bolagnaise/PowerSync/wiki/Installation#verify-setup). Before enabling automatic dispatch, configure [Smart Optimization](https://github.com/bolagnaise/PowerSync/wiki/Optimization-Settings), check [HA optimiser access](https://github.com/bolagnaise/PowerSync/wiki/HA-Optimiser-Access), and confirm the selected route supports control

To change an existing installation, open **Settings > Devices & Services > PowerSync > Configure** and follow the [configuration index](https://github.com/bolagnaise/PowerSync/wiki/Configuration). Each section has its own settings; you do not need to repeat initial setup.

> **Tesla Powerwall users — two options:**
> - **Home Assistant integration (this repo):** Monitoring, dashboards and manual controls remain free. HA optimiser access is A$4/month directly, or qualifying recurring GitHub sponsorship from US$3/month while active. Direct signup gives one seven-day HA trial with no card when PowerSync can identify your battery system (one trial per system); otherwise a card is required and billing continues automatically after the trial until cancelled. GitHub sponsorship starts paying immediately. [Activation and subscription guide](https://powersync.cc/ha-optimiser). Tesla provider sign-in remains separate from optimiser activation.
> - **[PowerSync Cloud](https://powersync.cc/#cloud) (from A$5/month, free 7-day trial with no card):** No Home Assistant required. Fully hosted service — sign in with Tesla, choose your retailer (Amber, GloBird, Energy Locals), and PowerSync handles negative-price protection, AEMO spike export, and real-time monitoring entirely in the cloud. Includes iOS/Android apps.

---

## Installation

### Prerequisites

- Home Assistant with [HACS](https://hacs.xyz/) installed
- A supported battery system with network access, or existing Home Assistant sensors for a custom/external controller setup
- Electricity provider credentials where required: Amber API token, Localvolts API key + Partner ID, Flow Power API key from **More > Web Data Access**, or Octopus Saving Sessions credentials

### Steps

[![Add Repository to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=bolagnaise&repository=PowerSync&category=integration)

Or manually:

1. Open HACS > three dots > Custom repositories
2. Add `https://github.com/bolagnaise/PowerSync` (Category: Integration)
3. Download PowerSync and restart Home Assistant
4. Settings > Devices & Services > Add Integration > "PowerSync"
5. Follow the [installation guide](https://github.com/bolagnaise/PowerSync/wiki/Installation) for your provider, battery system and setup checks

---

## Documentation

The [wiki](https://github.com/bolagnaise/PowerSync/wiki) covers the Home Assistant integration across all supported batteries and connection methods. Start with the task you need:

- [Find a setting](https://github.com/bolagnaise/PowerSync/wiki/Configuration) — follows the actual Configure menu, including conditional and Advanced entries
- [Enter tariffs and time periods](https://github.com/bolagnaise/PowerSync/wiki/Tariffs-and-Time-Periods) — rates, weekdays, overnight periods, seasons and saving changes
- [Configure optimization](https://github.com/bolagnaise/PowerSync/wiki/Optimization-Settings) — goals, reserves, forecasts and dispatch limits
- [Use controls and automations](https://github.com/bolagnaise/PowerSync/wiki/Controls-and-Automations) — HA entities/services and PowerSync automation actions
- [Connect the mobile app](https://github.com/bolagnaise/PowerSync/wiki/Mobile-App) — client setup and navigation
- [Check current limitations](https://github.com/bolagnaise/PowerSync/wiki/Known-Limitations) — known configuration issues and precautions

## Features

| Feature | Description | Wiki |
|---------|-------------|------|
| **Battery System Setup** | Tesla, FoxESS, Sigenergy, GoodWe, Sungrow, AlphaESS, ESY Sunhome, Solax Hybrid, SAJ H2/HS2, Fronius GEN24 storage, Neovolt / Bytewatt, SolarEdge, Anker Solix, and custom/external controller setup guides | [Setup Guide](https://github.com/bolagnaise/PowerSync/wiki/Battery-System-Setup) |
| **Smart Optimization** | Built-in LP optimizer calculates optimal charge/discharge schedule using prices, solar, and load. Optional controls include Profit Max, Charge By Time, auto-applied forecast reserve, selected household load history, planned EV load, and measured quota settlement for GloBird ZeroHero/ZeroCharge and CovaU SolarMax. **Solar forecasting via Solcast, Open-Meteo Solar Forecast, or Volcast must be configured for accurate scheduling.** Optional [AI Plan Explanation provider eligibility and billing guidance](https://github.com/bolagnaise/PowerSync/wiki/Optimization-Settings#ai-plan-explanation) is available in the Smart Optimization guide. | [Details](https://github.com/bolagnaise/PowerSync/wiki/Smart-Optimization) |
| **Flexible Exports** | Reads a fail-closed operating envelope from separately certified site equipment exposed in Home Assistant. This release is monitoring-only while the required SAPN site soak is completed; active enforcement remains release-gated. PowerSync is not a CSIP-AUS client and provides no network-limit override. | [Details](https://github.com/bolagnaise/PowerSync/wiki/Network-Export-Limits) |
| **EV Smart Charging** | Coordinate EV charging with battery optimization. Smart Schedule can charge from any source, solar + home battery, or solar only; Solar Surplus, Scheduled Charging and Price-Level Charging are separate modes | [Details](https://github.com/bolagnaise/PowerSync/wiki/EV-Smart-Charging) |
| **Advanced Features** | Curtailment, network monitoring, demand charges, weather and solar forecasts, updates, and the optional Cloud energy-flow reporter | [Details](https://github.com/bolagnaise/PowerSync/wiki/Advanced-Features) |
| **Sensors** | Core power sensors, daily energy tracking, FoxESS Modbus sensors, optimizer status | [Full List](https://github.com/bolagnaise/PowerSync/wiki/Sensors) |
| **Services** | Force charge/discharge, hold SOC, TOU sync, backup reserve, inverter curtailment, **off-grid/reconnect** | [Reference](https://github.com/bolagnaise/PowerSync/wiki/Services-Reference) |
| **Troubleshooting** | Connection issues, debug logging, common fixes | [Guide](https://github.com/bolagnaise/PowerSync/wiki/Troubleshooting) |

### EV site import limits

Smart Schedule passes the optimizer's configured grid-import limit to the live EV controller.
The controller uses the lowest available positive limit from the EV session, optimizer, Tesla site and Home Power settings.
Deadline charging remains dynamically adjustable; reaching a departure target does not override site capacity.
The first Smart Schedule command checks live site headroom for every charger type and waits if telemetry is unavailable.
Deadline sessions skip discretionary battery-charge reservation in both initial and periodic control, including shared Tesla sessions.
An explicit EV session limit can reduce the site limit but cannot increase it.

Whole-site power balancing uses site power telemetry.
Optional per-phase current protection additionally requires fresh mains-current sensors in amps; a grid-power sensor in kW cannot be selected as a phase-current sensor.

For Tesla BLE bridges, see [charging freshness and command confirmation](docs/tesla-ble.md#tesla-ble-reliability)
for the PedroKTFC and yoziru firmware packages, recovery inspection, and held-command requirements.
To control the car through Home Assistant's own Bluetooth instead of a bridge, see [the ha-tesla-ble integration](docs/tesla-ble.md#ha-tesla-ble).

### Custom tariff daily supply charge

For a static custom tariff uploaded to Tesla, `daily_supply_charge` is an
optional decimal amount in the tariff currency **per day**. Set it when your
contracted supply charge differs from the selected tariff template. If it is
omitted, PowerSync uses that template's daily supply charge when available;
tariffs without either value keep their existing no-amount daily-charge row.

---

## Mobile App

Remote monitoring and control via iOS and Android.

**iOS:** [App Store](https://apps.apple.com/app/id6757113313) | **Android:** [Google Play](https://play.google.com/store/apps/details?id=com.powersync.mobile)

### Setup

1. Get your Home Assistant URL (local or Nabu Casa)
2. Create a **Long-Lived Access Token** in your HA profile
3. Enter URL + token in the app

### Features

- **Dashboard** — Live pricing, power flow, energy summary
- **Controls** — Force charge/discharge, backup reserve, off-grid/reconnect
- **Smart Optimization** — 24-hour battery schedule, action plan, cost tracking, Profit Max, and Charge By Time
- **EV Charging** — Smart scheduling, solar surplus, price-level charging
- **Automations** — Time, price, and grid-status triggers with battery/EV/grid actions
- **Settings** — Battery, EV, provider, and optimization configuration
- **Demo Mode** — Try the app without a Home Assistant connection using simulated data

<p align="center">
  <img src="docs/images/app-hero.png" alt="Dashboard — live energy flow, battery and today's weather" width="200"/>
  <img src="docs/images/app-optimization.png" alt="Optimizer — status and today's forecast" width="200"/>
  <img src="docs/images/app-action-plan.png" alt="Optimizer plan — inspecting a planned interval" width="200"/>
</p>
<p align="center">
  <img src="docs/images/app-price-chart.png" alt="Optimizer plan — 12 hours measured, 24 hours planned" width="200"/>
  <img src="docs/images/app-ev-charging.png" alt="EV Charging" width="200"/>
  <img src="docs/images/app-settings.png" alt="Settings" width="200"/>
</p>

---

## Documentation

- [Battery settings and manual controls](docs/battery-settings.md)
- [Electricity providers](docs/electricity-providers.md)
- [Solar forecasts, accounting and curtailment](docs/solar.md)
- [EV charging and shared chargers](docs/ev-charging.md)
- [Tesla EV charging](docs/tesla-ev-charging.md), [BLE setup](docs/tesla-ble.md) and [command recovery](docs/ev-command-recovery.md)
- [Diagnostic sharing and privacy](docs/diagnostics-privacy.md)
- [Read-only support](docs/remote-support.md)

The [wiki](https://github.com/bolagnaise/PowerSync/wiki) covers integration setup
and supported hardware. Legal policies are published on the website:
[Privacy](https://bolagnaise.github.io/PowerSync/privacy.html) and
[Terms](https://bolagnaise.github.io/PowerSync/terms.html).

## Development and testing

Use Python 3.12 and install `requirements-test.txt` into a dedicated virtual environment
to run the tests. This file pins the dependencies used by CI, the release regression
gate and private diagnostic replay containers; it is required for development and
is separate from the integration's Home Assistant runtime requirements in
`custom_components/power_sync/manifest.json`.

See [the regression guide](docs/regression-release-gate.md) for test commands and
release verification requirements.

Keep public documentation focused on user guidance and public development
interfaces. Backend deployment procedures and internal operational records are
maintained privately; credentials and customer diagnostics must stay out of Git.

## Sponsors

<!-- sponsors --><a href="https://github.com/barry-heap"><img src="https:&#x2F;&#x2F;github.com&#x2F;barry-heap.png" width="60px" alt="User avatar: Barry Heap" /></a><a href="https://github.com/richardkeit"><img src="https:&#x2F;&#x2F;github.com&#x2F;richardkeit.png" width="60px" alt="User avatar: Richard Keit" /></a><a href="https://github.com/drsamking86-coder"><img src="https:&#x2F;&#x2F;github.com&#x2F;drsamking86-coder.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/sgdodds"><img src="https:&#x2F;&#x2F;github.com&#x2F;sgdodds.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/Barbars11"><img src="https:&#x2F;&#x2F;github.com&#x2F;Barbars11.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/rpcai"><img src="https:&#x2F;&#x2F;github.com&#x2F;rpcai.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/greiginsydney"><img src="https:&#x2F;&#x2F;github.com&#x2F;greiginsydney.png" width="60px" alt="User avatar: Greig Sheridan" /></a><a href="https://github.com/Steve-gnome"><img src="https:&#x2F;&#x2F;github.com&#x2F;Steve-gnome.png" width="60px" alt="User avatar: steve" /></a><a href="https://github.com/upperdarkness"><img src="https:&#x2F;&#x2F;github.com&#x2F;upperdarkness.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/timothyarnold1982"><img src="https:&#x2F;&#x2F;github.com&#x2F;timothyarnold1982.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/JoshFAccord"><img src="https:&#x2F;&#x2F;github.com&#x2F;JoshFAccord.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/Muleo14"><img src="https:&#x2F;&#x2F;github.com&#x2F;Muleo14.png" width="60px" alt="User avatar: Sam" /></a><a href="https://github.com/hornet77al"><img src="https:&#x2F;&#x2F;github.com&#x2F;hornet77al.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/ByteSizeFlash"><img src="https:&#x2F;&#x2F;github.com&#x2F;ByteSizeFlash.png" width="60px" alt="User avatar: Darren" /></a><a href="https://github.com/mattkellaway"><img src="https:&#x2F;&#x2F;github.com&#x2F;mattkellaway.png" width="60px" alt="User avatar: Matt" /></a><a href="https://github.com/nitro182"><img src="https:&#x2F;&#x2F;github.com&#x2F;nitro182.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/permezel"><img src="https:&#x2F;&#x2F;github.com&#x2F;permezel.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/skandiah94"><img src="https:&#x2F;&#x2F;github.com&#x2F;skandiah94.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/rativiv"><img src="https:&#x2F;&#x2F;github.com&#x2F;rativiv.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/tyler-gei"><img src="https:&#x2F;&#x2F;github.com&#x2F;tyler-gei.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/Philo21"><img src="https:&#x2F;&#x2F;github.com&#x2F;Philo21.png" width="60px" alt="User avatar: Phillip" /></a><a href="https://github.com/GregoryDC"><img src="https:&#x2F;&#x2F;github.com&#x2F;GregoryDC.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/dakoellis"><img src="https:&#x2F;&#x2F;github.com&#x2F;dakoellis.png" width="60px" alt="User avatar: " /></a><a href="https://github.com/ToggleMeButton"><img src="https:&#x2F;&#x2F;github.com&#x2F;ToggleMeButton.png" width="60px" alt="User avatar: " /></a><!-- sponsors -->

## Support

- **Discord:** https://discord.gg/eaWDWxEWE3 — bug reports, feature requests, and support
- **Wiki:** https://github.com/bolagnaise/PowerSync/wiki

## License

Copyright (c) 2024–2026 Ben Boller. All rights reserved.

Source licensed under [PolyForm Noncommercial 1.0.0](LICENSE) for personal, hobby, and noncommercial use. The hosted HA optimiser verification service requires a separate subscription or qualifying active sponsorship. This does not change the source licence.

**Commercial use is prohibited without prior written permission from the copyright holder.** This includes use within a commercial organisation, integration into a paid product or service, and redistribution as part of a commercial system. To enquire about a commercial licence, contact [dev@powersync.cc](mailto:dev@powersync.cc).
