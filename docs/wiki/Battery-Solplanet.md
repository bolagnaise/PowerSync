# Solplanet battery

PowerSync connects through the [Solplanet Home Assistant integration](https://github.com/calvinbui/home-assistant-solplanet). Install and configure it first, then select **Solplanet integration** in [Battery connection method & sensors](Connection-Methods). PowerSync validates the selected entry's required entities and schedule actions before saving.

The connection provides battery SOC and power, PV, grid and home-load telemetry, and schedule-based battery charge and discharge, backup reserve and optimizer control. If no home-load sensor is available, PowerSync estimates load from solar, grid and battery power. Verify readings against the Solplanet integration and measured power before relying on automation.

## Setup and connection settings

Choose the inverter's total AC rating during initial setup. For an existing Solplanet battery, use **Configure > Solplanet connection**; this menu appears for the Solplanet battery route. Saving these settings reloads the PowerSync integration and retains the selected Solplanet entry.

| Field | Meaning and limits |
| --- | --- |
| Inverter AC capacity | Total inverter AC rating in kW; also used as the maximum battery charge and discharge power. Default 10 kW; range 1–250 kW in 0.1 kW steps. |
| Inverter efficiency | Estimated conversion efficiency used to calculate DC input capacity for PV and battery discharge. Default 94%; range 50–100% in 0.1% steps. This is an assumption, not measured efficiency. |
| Dynamic adjustment of battery output to avoid PV curtailment | On by default. Adjusts battery discharge during a PowerSync-requested export to leave room for PV. When off, PV headroom adjustment and probes are disabled; applicable battery and export limits still apply. |

PowerSync retains the optimizer battery capacity, defaulting to 51.2 kWh on new entries. Select the integration entry in the shared connection step, not on this settings screen.

## Battery export and solar generation

Solplanet inverters can prioritize battery discharge over PV and curtail PV when output approaches inverter capacity. Dynamic adjustment uses measured PV and battery power, the configured AC capacity and estimated efficiency to adjust the battery discharge limit. It reserves initial headroom and periodically probes for hidden PV; low measured and forecast solar can bypass the adjustment. Stale or missing readings hold the last limit; at the start of an export without usable readings only 200 W is initially reserved. This feedback reduces curtailment but cannot guarantee prevention, particularly between readings. Check measured PV, battery and grid power on your system.

The feedback changes the schedule output-power number, not the schedule slots. PowerSync normally checks every 30 seconds; upstream readings may update less frequently. Stopping or replacing an export ends tracking; tracking does not resume after a Home Assistant restart until PowerSync issues a new discharge command.

## Schedules and restoration

The upstream integration must provide **Replace Schedule Day** and **Clear Schedule** actions. Force charge, discharge or a zero-power hold replaces the day's complete slot list with a temporary slot. Slots are limited to 1–4 whole hours and cannot cross midnight. Restoring calls Clear Schedule for all days and selects Self-consumption mode, removing schedule slots from every day. Review existing schedules before using these controls.

## Meter-based curtailment

To use [Curtailment settings](Curtailment), enable the meter's **Import current limit** and **Export current limit** diagnostic sensors in the Solplanet integration. Choose the **Solplanet grid meter** if more than one eligible meter is available; a single eligible meter can be selected automatically. PowerSync captures the meter settings before applying zero-export curtailment and attempts to restore them afterwards. A pending or failed restoration needs attention; verify the meter settings and actual grid power rather than treating a command as proof of the physical outcome.
