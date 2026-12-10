# Solplanet battery

PowerSync connects through the [Solplanet Home Assistant integration](https://github.com/calvinbui/home-assistant-solplanet). Install and configure it first, then choose either **Solplanet integration — monitoring only** or **Solplanet integration — battery control + curtailment** in [Battery connection method & sensors](Connection-Methods). Both use the same telemetry. The control profile also validates the selected entry's control entities and schedule actions.

Both profiles provide battery SOC and power, PV, grid and home-load telemetry. The control profile additionally supports schedule-based battery charge and discharge, backup reserve and optimizer control. The monitoring-only profile does not command the Solplanet battery or meter. Switching from control to monitoring first attempts to restore PowerSync-controlled settings; check any reported pending restoration. When no direct home-load reading is available, PowerSync estimates load from inverter AC power plus grid import (or minus grid export). If inverter power is unavailable or has unrecognized units, it warns and falls back to solar, grid and battery power. The home-load sensor attributes show the selected method and inverter entity. This calculation assumes the inverter reports signed net AC power; verify it during grid charging as well as export. Control is blocked when required telemetry is unavailable or a power reading used for control is not reported in W, kW or MW. Verify readings against the Solplanet integration and measured power before relying on automation.

**Limitation:** This profile is intended for a single battery, inverter and site meter. PowerSync selects telemetry entities from the selected Solplanet integration entry independently; it does not select or aggregate multiple devices or distinguish a main meter from a submeter. If the entry exposes multiple batteries, inverters or meters, including a submeter on a single system, readings may come from different devices or the wrong meter. Do not rely on the resulting site totals or plans without verifying the selected entities against the Solplanet integration.

## Setup and connection settings

For the control profile, choose the inverter's total AC rating during initial setup. For an existing control installation, use **Configure > Solplanet connection**. Switching from monitoring to control opens these settings before the new profile is saved. Monitoring Mode remains enabled after the switch; disable it separately to permit battery control. Saving these settings reloads the PowerSync integration and retains the selected Solplanet entry.

| Field | Meaning and limits |
| --- | --- |
| Inverter AC capacity | Total inverter AC rating in kW; also used as the maximum battery charge and discharge power. Default 10 kW; range 1–250 kW in 0.1 kW steps. |
| Inverter efficiency | Estimated conversion efficiency used to calculate DC input capacity for PV and battery discharge. Default 94%; range 50–100% in 0.1% steps. This is an assumption, not measured efficiency. |
| Dynamic adjustment of battery output to avoid PV curtailment | On by default. Adjusts battery discharge during a PowerSync-requested export to leave room for PV. When off, PV headroom adjustment and probes are disabled; applicable battery and export limits still apply. |

Enter the battery's usable capacity in kWh and its maximum charge and discharge powers in kW during Smart Optimization setup. Use the battery's specifications rather than assuming they match the inverter rating. These values are planning inputs; you can change them later in Smart Optimization settings. Select the integration entry in the shared connection step, not on this settings screen.

## Battery export and solar generation

Solplanet inverters can prioritize battery discharge over PV and curtail PV when output approaches inverter capacity. Dynamic adjustment uses measured PV and battery power, the configured AC capacity and estimated efficiency to adjust the battery discharge limit. It reserves initial headroom and periodically probes for hidden PV; low measured and forecast solar can bypass the adjustment. Stale or missing readings hold the last limit; at the start of an export without usable readings only 200 W is initially reserved. This feedback reduces curtailment but cannot guarantee prevention, particularly between readings. Check measured PV, battery and grid power on your system.

The feedback changes the schedule output-power number, not the schedule slots. PowerSync normally checks every 30 seconds; upstream readings may update less frequently. Stopping or replacing an export ends tracking; tracking does not resume after a Home Assistant restart until PowerSync issues a new discharge command.

## Schedules and restoration

The upstream integration must provide **Replace Schedule Day** and **Clear Schedule** actions. Force charge, discharge or a zero-power hold replaces the day's complete slot list with a temporary slot. Slots are limited to 1–4 whole hours and cannot cross midnight. Restoring calls Clear Schedule for all days and selects Self-consumption mode, removing schedule slots from every day. Review existing schedules before using these controls.

## Meter-based curtailment

With the control profile and battery export curtailment enabled, PowerSync uses the selected Solplanet V2 gateway's main meter to request a phase-balanced, absolute 0 W export limit when export earnings fall below the configured threshold. It requests a 0 W communications-loss fallback after 30 seconds. The monitoring-only profile never writes meter settings.

Choose the **Solplanet grid meter** if more than one eligible meter is available; a single eligible meter can be selected automatically. PowerSync records the existing meter settings before changing them and restores them when export becomes economic or control is relinquished. It retains a recovery record after an interrupted or unconfirmed write and will not overwrite settings that have changed externally. If recovery is pending, check the PowerSync logs, meter settings and connectivity before changing control profiles or disabling the integration.

The command and settings readback do not prove physical export has stopped. Firmware behavior and the installed Solplanet integration version can differ; verify actual grid power and the meter's settings on your system, including the communications-loss behavior, before relying on automatic control. Avoid running another automation that changes the same meter while PowerSync owns it.
