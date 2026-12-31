# Dashboard Setup

The **Tariff today** card matches period names to both the import and export rates. For AGL Battery Rewards, an ordinary period that shares the reward period's import price keeps its own name; check the Export column for the reward rate and its hours.

PowerSync includes an **auto-generated Lovelace dashboard** that adapts to your configuration. The dashboard checks which entities exist and only builds cards for features you have set up.

In the **Right now** tile, active Solar, Home, Battery, and Grid state labels use the same bright colour as their power readings. Idle and unavailable flow states stay muted.

The Solar, Home, Battery and Grid readings in **Right now** are buttons, as in the mobile app. Select one to see its live value, a day of power or a rolling week, month or year of energy (use the arrows to go back in time), the totals for that period, and links to related cards such as **Battery health** or **Tariff today**. Where the inverter reports its solar strings, Solar also lists each string's power now and, in the Day view, the energy it generated. Powerwall strings show power only. Grid shows import above the line and export below; Battery shows discharge above and charge below. Day power comes from the Home Assistant recorder and energy totals from PowerSync's calendar history. Up to two cars that are plugged in at home (or drawing power) also appear as tiles; select one to jump to **Car charging**.

The Home, Battery, Grid and Solar rows in **Today so far**, and the same names under the **Energy since midnight** graph, open these details too.

In monitoring mode PowerSync plans but does not control the battery, so the **Right now** headline describes what the battery is measured doing (charging, powering the home, or idle). The plan's intended action is shown separately, for example "The plan would charge now.", and upcoming changes read "Next it would…" rather than "will".

When the optimiser plans a charge but no charge command is active, the headline also follows the measured battery. If the battery is discharging or idle instead, for example while the Powerwall runs its own calibration, the card shows what the battery is doing and adds "The plan is to charge now, but the battery is not charging."

A planned export works the same way. Until the optimiser's discharge command is active, or after it has ended, the headline describes what the battery and grid are measured doing (for example "Solar is powering the home and charging the battery.") and adds "The plan is to export now, but the battery is not exporting." While an optimiser discharge command is running, "Next it will…" names the plan's next change, such as powering the home when the export ends.

The weather chip at the top of **Right now** shows the current temperature and today's high and low. Tap it for today's summary: high and low, average cloud cover between dawn and dusk (with an hourly bar), and total daylight from dawn to dusk, with sunrise and sunset marked on the sun's path. Temperatures and cloud cover come from the Home Assistant weather entity chosen in PowerSync's weather settings (or the first available one) through `weather.get_forecasts`; dawn, sunrise, sunset and dusk come from your Home Assistant location. Without a weather entity the chip shows daylight only. If PowerSync started after dawn, the cloud average covers the forecast from that hour and says so.

To add a location label to the weather summary, open **Settings → Devices & services → PowerSync → Configure → Advanced settings → Weather & solar forecast** and enter a **Weather display location**. Use a suburb, home name or any label you prefer. Leave the field blank to hide the label. Weather comes from the selected Home Assistant weather entity, and daylight times use Home Assistant's home location.

## HACS Frontend Cards

PowerSync bundles the dashboard strategy, price charts, and animated energy-flow card. Install these via HACS > Frontend only where noted:

- `button-card` — Not needed by the current dashboard. Only the older fallback layout uses it.
- `power-flow-card-plus` — Optional fallback/additional power-flow card for custom dashboards

### Optional: Tesla-Style Energy Flow (v2.6.5+)

This used to require the external `tesla-style-solar-power-card` HACS card. Current PowerSync releases no longer use that external card for the auto-generated dashboard.

PowerSync now registers its own built-in `custom:power-sync-energy-flow` card and uses it automatically for the dashboard power-flow scene, with full entity mapping including:
- Core sensors (solar, grid, battery, home load)
- EV charging power (when EV is configured)
- Individual PV arrays (when available)
- Weather entity for dynamic backgrounds
- Sun entity for day/night theming

You do not need to install `tesla-style-solar-power-card` for the PowerSync dashboard. `power-flow-card-plus` remains optional for custom dashboards and as a legacy fallback path.

## Installation

The dashboard is auto-created when PowerSync loads. It appears in your sidebar as **PowerSync**.

**No manual YAML configuration is required.** All cards are built dynamically based on your configured entities.

If you don't see it:
1. Restart Home Assistant
2. Refresh your browser
3. Check Settings > Dashboards — "PowerSync" should appear

## Built-In PowerSync Panel

The integration also registers a built-in PowerSync panel served from the integration frontend. It provides PowerSync-native views for live status, controls, optimizer settings, tariff/price charts, EV charging, and the animated energy-flow scene. The panel uses the same entities and HTTP endpoints as the mobile app, so sections appear only when the matching feature is configured.

For the energy-flow scene, optional weather and PV string entities are auto-detected where possible. Tesla local pairing adds off-grid controls and Powerwall block health details when available.

## Dashboard Layout

The dashboard uses the same look as the PowerSync cloud app: dark navy cards, DM Sans text and mono numbers, and the same colours for solar (yellow), battery (green), grid import (cyan), export (red) and home (violet). It follows your Home Assistant light or dark theme.

Two full-width cards sit at the top:

- **Right now** says in a sentence what the battery is doing and why, with charge level, export floor, backup time, and live solar, home, battery and grid power.
- **Optimiser plan** shows the last 12 hours as measured and the next 24 hours as planned: import and export prices, the battery's charge level, what the battery will do each interval, and car charging. Past car charging comes from the **EV Power** sensor, which follows one car at a time. Hover over the chart, or focus it and use the arrow keys, to read any interval. Below the chart are the upcoming charge and export windows and the reserve details. The refresh button fetches the latest plan.

The other cards sit in one to three columns, depending on screen width.

Hover over or tap the **Prices today**, **Energy since midnight**, **Load forecast**, **Planned battery power**, and **Solar and load forecast** graphs to see the time and values. You can also focus a graph and use the left and right arrow keys; press Escape to dismiss the tooltip. Power values use kW, prices use your tariff’s minor currency unit per kWh, and battery power above zero means charging.

The **Solar and load forecast** shows the solar your panels are forecast to produce, including any solar the plan expects to curtail. The plan books curtailment only where it would really happen: when export earnings are negative or an export limit leaves nowhere else for the solar to go. Spare solar that would export at 0c (for example during a free import window with a full battery) is planned as export, matching automatic Solar Curtailment, which leaves export on at exactly 0c by default.

The **Planned battery power** graph leaves out time labels that would overlap, including midnight close to the start of the plan. Labels adapt to the card width; hover, tap, or use the arrow keys to see the exact time for any bar.

### Optimiser settings

The **Optimiser settings** card starts with one line saying what the optimiser is doing, for example *Smart Optimization is planning only. Monitoring mode is on, so no battery commands are sent.*

- **Smart Optimization** and **Monitoring only** come first. If HA optimiser access is unavailable, the Smart Optimization switch is greyed out and the card says what to fix. It can always be turned off. On a read-only battery connection, such as Sungrow iHomeManager, **Monitoring only** is greyed out because it is always on.
- **Battery goal** is one choice: **Standard**, **Profit Max** or **Cost Neutral**. Each has a one-line description. The goal that is on shows anything stopping it, such as a missing maximum grid export for Profit Max solar export, or today's Cost Neutral progress. A goal chosen while Smart Optimization is off is saved and used when it is turned on.
- **Charge by time** works with any goal and shows its target.
- **Fine tuning** and **Updates** hold the remaining switches.

The Smart Optimization settings dialog shows car charging inputs only once a vehicle or charger is set up, unless one is already turned on.

The same switch entities still drive every control, so automations and existing dashboards are unchanged.

### Solar inverter controls

The **AC inverter** card provides **Load Follow**, **Stop**, and **Restore** directly in the dashboard, without requiring the HACS button-card. Load Follow requests home-load following or zero export, depending on the inverter; Stop requests zero output; Restore returns normal operation. Tap an action twice to confirm. Controls are disabled when inverter status is unknown, unavailable, offline, or in error. A sent request does not confirm a physical change: check inverter status and measured solar power.

### Cards

Cards appear only when the matching feature or entities exist.

| Card | When it appears |
|------|-----------------|
| Right now | Core power sensors |
| Optimiser plan | Smart Optimization enabled |
| Battery controls | Battery system configured |
| Energy flow | Core power sensors |
| Plan explanation | Smart Optimization available |
| Tariff today | TOU tariff synced |
| Prices today | Price sensors exist |
| Amber forecast accuracy | Amber is your price provider |
| Today so far | Daily energy and cost sensors; adds EV charged today when EV charging is configured |
| Car charging | EV smart charging configured |
| Powerwall settings | Tesla Powerwall |
| Powerwalls | Powerwall local pairing configured |
| Optimiser settings | Smart Optimization available |
| Energy since midnight | Core power sensors |
| Load forecast | Load forecast or Smart Optimization available |
| Planned battery power | Smart Optimization active |
| Solar and load forecast | Forecast sensors exist |
| Battery health | Health sensor available |
| Powerwall status | Tesla Powerwall |
| Lifetime energy | Lifetime energy sensors |
| Powerwall local control | Powerwall local pairing configured |
| Solar curtailment | Curtailment configured |
| AC inverter | AC inverter configured |
| Solar strings | PV string sensors exist |
| Demand charge | Demand tracking enabled |
| AEMO spike monitor | Spike detection configured |
| Flow Power pricing | Flow Power configured |
| GloBird | GloBird account connected |
| CovaU | CovaU account connected |
| Grid export limit | Flexible export limits configured |
| System details | Your battery integration reports extra sensors (one card per group) |
| Missing frontend cards | A frontend card that some cards need is not installed |

**Solar Only** selects the source for a charging session started with **Start**. Automatic **Solar Surplus** charging is enabled separately under **Car charging → Modes → Solar Surplus**. Its controls appear only in the EV panel, rather than a duplicate switch in Optimiser settings.

### Amber forecast accuracy

For Amber users, the **Amber forecast accuracy** card shows whether forecast export price spikes actually happened, to help you decide on **Amber Forecast Confidence**.

- **Forecast spikes**, **Happened**, **Didn't happen** and **Hit rate** count the last 7 days. A spike is a forecast export price above your usual export price plus a margin (at least 10c/kWh). It counts as happened when at least half of the forecast rise settled.
- Choose **1 h before** or **4 h before** to compare the forecast Amber gave that long before each half hour.
- The chart shows the last 48 hours: the settled export price, the forecast drawn at the time it predicted, and a dot on each forecast spike (green happened, red didn't).
- After 2 days and at least 3 forecast spikes, the card suggests whether **Amber Forecast Confidence** suits your results. The setting itself stays in **Optimiser settings**.

Tracking starts when you update PowerSync, so the card fills in over the first few days. The same figures are in the `sensor.power_sync_amber_forecast_accuracy` sensor, whose state is the 1-hour hit rate. The card is for information only and does not change the optimiser.

### Configuring dashboard settings

Settings with a chevron open a configuration popup when you select their name or description. The toggle beside each setting still turns the feature on or off directly. The popup uses the dashboard's colours, fonts, borders and controls in both light and dark themes.

- **Smart Optimization** opens battery planning inputs, import/export limits, grid charging and EV-plan preferences supported by your installation.
- **Apply recommended reserve** opens the manual export floor used when automatic reserve is off.
- **Cost neutral** opens the daily supply charge.
- **Charge by time** opens the target charge level and local deadline.
- **Configure solar charging**, under **Car charging → Modes → Solar Surplus**, opens battery and price thresholds, buffer, delays and multiple-car preferences. The existing mode control remains the place to enable automatic charging.
- **Auto update** opens the scheduled local update time. An administrator must save schedule changes. Changing the time keeps the enabled state and other settings intact; it does not reload the integration.

Only the options you change are saved. Cancel or Escape discards your draft. Failed saves remain open with an error so you can retry. Controls that have no additional options remain simple toggles.

### Customizing the Layout

Select **Customize layout** at the top of the dashboard to rearrange it.

- **Move a card**: drag it by its handle, or use the arrow buttons to move it up, down or to the next column. The two full-width cards can be reordered or hidden but stay full width.
- **Hide a card**: select **Hide**. At least one card always stays visible.
- **Bring a card back**: select **Show hidden** to show hidden cards dimmed, then **Unhide** the ones you want.
- **Start again**: select **Reset layout** to restore the default order and show every card.

Select **Done** when you're finished. Your layout is saved in your browser, separately for one, two and three columns, so a phone and a desktop can each have their own order.

## Battery Controls

Choose how long to run for, then select **Charge**, **Discharge**, **Power the home** or **Hold charge**. Each button asks you to tap it a second time to confirm, so a stray tap never changes the battery. **Restore normal** appears while a manual mode is running. **Power limit** sets the charge or discharge rate (Max uses the fastest rate allowed), and **Custom discharge time** overrides the duration for discharges when it is set.

The duration selectors these controls use are created automatically by the integration. No manual helper setup is required.

## Battery Health

The Battery Health sensor (`sensor.power_sync_battery_health`) shows your battery's state of health as a percentage. How it gets populated depends on your battery system:

- **Sungrow, Sigenergy, GoodWe, AlphaESS, ESY Sunhome, FoxESS H3 Smart and PQ1, Neovolt/Bytewatt when exposed by the upstream integration** — State of health is read automatically. No setup required.
- **Tesla** — Complete Powerwall Local Control pairing for the TEDAPI/BMS health path, or use the capacity sensor blueprint below as a fallback.
- **FoxESS (H1/H3/H3-Pro/KH), Solax Hybrid, SAJ H2/HS2** — Not available; the sensor shows "Unknown".

See [Battery System Setup](Battery-System-Setup#powerwall-local-control-pairing) for Powerwall pairing and [Sensors](Sensors#battery-health) for full sensor details.

## Blueprints

### Battery Health from Capacity Sensor (Tesla)

If your Tesla Powerwall exposes a capacity sensor, you can use this blueprint to sync battery health data into PowerSync. It reads the current capacity, calculates degradation against the manufacturer spec, and calls `power_sync.sync_battery_health` every 6 hours.

> **Note:** Sungrow, Sigenergy, GoodWe, AlphaESS, ESY Sunhome, and FoxESS H3 Smart and PQ1 users don't need this blueprint — state of health is read directly from the inverter.

**Import:**

[![Import Blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https://github.com/bolagnaise/PowerSync/blob/main/blueprints/battery_health_from_powerwall_capacity_sensor.yaml)

Or manually: **Settings > Automations & Scenes > Blueprints > Import Blueprint** and paste:

```
https://github.com/bolagnaise/PowerSync/blob/main/blueprints/battery_health_from_powerwall_capacity_sensor.yaml
```

**Configuration:**

| Setting | Description | Example |
|---------|-------------|---------|
| **Capacity sensor** | Sensor reporting current battery capacity | `sensor.powerwall_capacity` |
| **Capacity sensor unit** | Whether the sensor reports in kWh or Wh | `kwh` |
| **Original capacity (Wh)** | Manufacturer spec total capacity | `13500` (1x Powerwall), `27000` (2x) |
| **Battery count** | Number of batteries (reporting only) | `1` |

## Battery command progress (v2.12.1563)

The battery controls and status summary show **Starting charge…** or **Starting discharge…** while a request awaits acknowledgement, then show the active duration. During cleanup they show **Restoring…** instead of the previous force-action countdown. Local V1R publishes pending requests before waiting for the gateway.

A manual Restore no longer reports failure solely because Native Max settings were restored while physical settling is still being checked. Control ownership and recovery remain held until verification finishes; settings and readback failures still report an error. Check measured Battery Power and Grid Power to confirm physical behaviour.

### Today’s weather and live power

The Right now weather chip shows the site’s current temperature, forecast high and low, cloud cover by hour, and today’s dawn, sunrise, sunset and dusk. Times use Home Assistant’s timezone. Missing cloud hours are shown as gaps and a partial average; hourly temperature ranges are labelled as estimates from available forecasts. Failed forecast refreshes retain same-day values with an out-of-date notice and retry after a minute. No weather entity is required for the daylight section.

The iOS and Android apps show the same weather details for Home Assistant connections after updating the integration and app. Older integrations hide the chip. Self-consumption status describes measured solar and battery flow, including solar powering the home while charging the battery. Energy-flow backgrounds without a car hide its labels.
