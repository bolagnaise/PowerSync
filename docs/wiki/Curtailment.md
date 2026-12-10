# Curtailment

Use **Configure > Advanced settings > Curtailment settings** to limit uneconomic export. Select the control path your installation supports in the field reference below. You can enable supported battery export control, DC solar control, or a separately configured [AC inverter](AC-Inverter-Curtailment).

The default threshold starts curtailment below zero export earnings. Configure **Curtail below export earnings** to change the threshold for your plan. The release threshold includes a deadband to stop rapid toggling. The control can wait when the home battery can absorb solar, when telemetry is stale, or while another controller owns the device.

Use the [solar production stop policy](Negative-Import-Solar) for negative retail import prices. That policy uses PV-production controls and a separately verified buy-price interval.

## Monitoring and recovery

Ordinary optimizer battery commands remain blocked in Monitoring mode. Curtailment can still be permitted by its separate explicit setting and supported route. Relinquishing a permission can restore limits PowerSync owns before saving it off. Previously owned state and pending recovery need their own readback; neither a monitoring status nor an API acknowledgement proves every physical output is unchanged.

Monitoring-only battery connections do not become full-control routes because a curtailment option exists. An independently configured AC inverter can have separate capability and ownership. Do not point an AC controller at the battery's own Modbus endpoint; the setup/runtime guards are intended to prevent that conflict.

## Verify

Compare real export price, active permission/path, logs, inverter readback and measured grid/solar/battery power in one time window. A status such as Active or a successful write is weaker evidence than independent readback and physical telemetry. Consult the [battery references](Battery-System-Setup) for each control mechanism.

<a id="off-grid-curtailment-in-the-optimizer-v2120"></a>

## Off-Grid Curtailment in the Optimizer

When enabled in Battery Setup > Local Control, the optimizer can physically disconnect the Powerwall from the grid during low-value export periods. A verified open grid connection prevents export. Check the gateway grid status after requesting islanding or reconnection.

The optimizer identifies idle or self-consumption periods where export value is below 1 c/kWh, the retail import rate is nonnegative, and projected SOC is at least 98%, then groups them into runs of at least 15 minutes to avoid rapid reconnection cycling. A reconnect window is automatically inserted before any upcoming charge period.

**Requirements:**
- Tesla Powerwall with completed gateway pairing
- Off-grid curtailment enabled in Battery Setup > Local Control
- Optimizer enabled

**Safety gates:**
- SOC floor (default 40%) — won't go off-grid below this battery level
- Daily duration cap (default 6 hours)

When the optimizer is enabled, the independent curtailment loop is bypassed to prevent conflicts. If the optimizer is disabled, the independent curtailment loop still works.

When solar is available off grid, it can serve the home and charge the battery. The battery supplies the shortfall. Check expected load and available reserve before enabling automatic islanding.

---

## Field reference

Available permissions depend on the selected battery and connection.

### Curtailment settings — existing installation

| Field | Meaning / input | Fallback / limits |
| --- | --- | --- |
| Enable battery export curtailment | Stop battery export when earnings fall below the configured threshold (negative earnings by default). This controls the battery/Tesla path only; supported DC solar curtailment has its own opt-in. | Saved/detected value or the form’s shown fallback |
| Solplanet grid meter | For a Solplanet battery, select the meter used for zero-export curtailment. A single eligible meter is selected automatically; multiple eligible meters require a selection. Enable its import and export current limit diagnostic sensors first. See [Solplanet meter-based curtailment](Battery-Solplanet#meter-based-curtailment). | Solplanet only; an eligible meter is required when battery export curtailment is enabled. |
| Enable separate AC-coupled inverter shutdown | Shut down a separate AC-coupled or string solar inverter (Fronius, Sungrow, GoodWe, Enphase) when export earnings drop below the configured threshold (negative earnings by default). Do not enable this for the hybrid battery inverter already configured as the battery system. | Saved/detected value or the form’s shown fallback |
| Curtail below export earnings | The normal automatic trigger is below 0 c/kWh; export at exactly 0 c/kWh is not curtailed. A non-zero custom threshold retains a 0.2c/kWh release deadband. | -100.0–200.0 c/kWh; step 0.1 |
| Allow curtailment control in Monitoring Mode | When explicitly enabled, automatic curtail and restore commands may run while Monitoring Mode continues to block every unrelated battery, EV, and inverter dispatch command. Curtailment can change solar output or inverter export settings. | Saved/detected value or the form’s shown fallback |
| Enable DC solar curtailment | Reduce DC solar output when export earnings drop below the configured threshold (negative earnings by default). This is independent of battery export curtailment and requires Modbus write access; Monitoring Mode also requires curtailment-control permission. | Saved/detected value or the form’s shown fallback |
| Enable Powerwall off-grid fallback | Allow PowerSync to temporarily island the Powerwall when export curtailment is needed but no AC inverter curtailment path is configured or available. | Saved/detected value or the form’s shown fallback |
