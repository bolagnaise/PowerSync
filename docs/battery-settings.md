# Battery settings and manual controls

- [Learning battery round-trip efficiency](#learning-battery-round-trip-efficiency)
- [Manual charge and discharge timing](#manual-battery-timing)
- [Minimum battery export price and Solar Export](#minimum-battery-export-price)
- [Powerwall calibration deferral](#powerwall-calibration-delay)
- [Storm Watch notifications](#tesla-storm-watch-notifications)

<a id="manual-battery-timing"></a>

## Manual charge and discharge timing

In **Battery controls**, enable **Custom charge/discharge time**. Choose **Run for** and type the hours and minutes, or choose **Until** and enter a finish time such as `18:30`. Both **Charge** and **Discharge** use this timing. The duration + and − buttons change it by one minute. Tap your action twice to confirm; changing timing or power requires confirmation again.

Quick duration buttons return Charge and Discharge to preset timing. **Hold charge** and **Power the home** continue to use the preset Run for duration. Custom duration values initialize from the existing discharge Custom selection; existing entity IDs and saved discharge settings remain compatible.

Until uses the timezone configured in Home Assistant, even when your browser uses another timezone. The preview says today or tomorrow. It selects the next real occurrence of that time: a skipped daylight-saving time is skipped, and a repeated time uses its next occurrence. The remaining duration rounds up to whole minutes, so the timer can finish less than one minute after the entered time. A next occurrence beyond 24 elapsed hours is rejected.

### Service calls

Both `power_sync.force_charge` and `power_sync.force_discharge` accept `duration` as a whole number of minutes from 1 to 1440, or `until` as an `HH:mm` string. Supply only one timing field. Omitting both retains the 30-minute default.

```yaml
action: power_sync.force_charge
data:
  duration: 77
```

```yaml
action: power_sync.force_discharge
data:
  until: "18:30"
```

Existing `duration: Custom` discharge automations still resolve the saved custom duration. The same value is accepted for charge. Provider restrictions still apply: Amber overrides support at most 240 minutes; FoxESS supports at most 1092 minutes; SolaX and Neovolt must support the requested native duration. Solplanet dispatch uses the integration's 1–4 hour schedule slots, cannot cross midnight, and rejects requests that do not fit. It replaces that day's complete schedule, including any previously configured slots. SolaX native charge schedules cannot represent an exact 24-hour window. Unsupported requests fail before taking ownership or changing an existing timer.

### Solplanet Home Assistant integration

PowerSync's Solplanet compatibility requires the
[Solplanet Home Assistant integration by calvinbui](https://github.com/calvinbui/home-assistant-solplanet).
Install and configure it in Home Assistant first, then select its integration
entry in PowerSync.

In Home Assistant, enable the Solplanet meter's **Import current limit** and
**Export current limit** sensors. These diagnostic entities are disabled by
default; open the Solplanet integration's meter device, show disabled entities,
and enable them individually.

Select **Solplanet — via Solplanet Home Assistant integration** and enter the
inverter AC capacity. PowerSync uses that value as both the maximum battery
charge and discharge power. The optimizer battery capacity remains at its
existing value (51.2 kWh by default for new entries). PowerSync uses the
selected integration entry's battery, meter, work-mode, schedule power, and
Schedule Configured entities. Battery power is treated as negative while
charging and positive while discharging; grid power is positive while
importing and negative while exporting. When no house-load sensor is available,
PowerSync estimates load from inverter AC power plus grid power when available,
falling back to solar, grid, and battery power otherwise.

Solplanet inverters can prioritise battery discharge over PV generation.
When battery output approaches the inverter's capacity, the inverter may
curtail PV to stay within its output limit. PowerSync's dynamic adjustment
reduces the battery discharge limit to leave room for PV, then adjusts it as
conditions change. This is an estimate based on available telemetry and
assumed efficiency, so it cannot guarantee that PV will never be curtailed.

Set **Inverter AC capacity** to the inverter's total AC rating.
**Dynamic adjustment of battery output to avoid PV curtailment** is on by
default, including for existing installations. When off, PowerSync sends the
requested battery discharge power without a PV reserve, live adjustments or
curtailment probes; PV may be curtailed. The battery maximum, configured grid
export limit and network export guard still apply. Changing this setting reloads
the integration.

When dynamic adjustment is on, PowerSync uses
live Solplanet PV and battery power, not inverter AC output, to manage
headroom during a PowerSync-requested battery export. At the
start it reserves the measured PV plus 200 W. It then targets the inverter's
DC input capacity minus measured PV minus 50 W. DC capacity is the AC rating
divided by the **Inverter efficiency** setting, which defaults to 94% (10,000 W
AC is about 10,638 W DC) and accepts 50-100%, subject to the requested power and
battery maximum. It increases the battery limit in steps of at most 250 W,
or reduces it when PV needs the capacity. Changes of 100 W or less are
ignored to limit unnecessary writes, so actual headroom can differ from 50 W.
The efficiency is a setting, not a measurement. When both the current
optimizer solar forecast and fresh measured PV are strictly below 200 W,
PowerSync bypasses the PV reserve, headroom and probes and applies the permitted
requested battery power. It returns to live-PV feedback when either reading is
200 W or higher or the forecast is missing or stale. Stale or missing live
telemetry still holds the last limit. A forecast is fresh for up to twice the
configured optimization interval.

About every five minutes, when the battery is discharging close to its limit,
PowerSync briefly reduces the limit by 200 W to reveal capacity for potentially
curtailed PV. It waits for fresh, settled readings and requires a measured
battery decrease of at least 200 W before completing the probe. Because this
equals the probe step, measurement variation may prevent confirmation even if
the battery responded. For the probe result it uses
the higher of the pre- and post-probe PV readings. A probe that cannot confirm
a decrease is abandoned after three fresh samples. The requested power, battery
maximum and network export guard continue to apply. Optimizer exports use the
guarded `power_w` command; manual exports use their requested power.

The Solplanet coordinator checks every 30 seconds; the Solplanet integration
normally updates these sensors every 60 seconds. PowerSync requires paired
PV and battery readings no more than 150 seconds old, and waits for new
readings at least 60 seconds after a power change. If readings are stale or
unavailable, it holds the last limit and logs a warning. If they are unavailable
when an export starts, it reserves only 200 W until readings return, so PV can be
curtailed. Failed writes are retried; stopping or replacing an export ends
tracking. Tracking is in memory and is not recovered after a Home Assistant
restart until PowerSync issues a new discharge command. This feedback reduces
curtailment but cannot prevent it between readings, and changing clouds can
affect probe results. Verify the behavior on your inverter before relying on it.

Adjustments change the schedule output-power number, leaving schedule slots
unchanged. The Solplanet integration still reads and writes the full schedule
payload internally. Optimizer hardware-window extensions can still replace the
schedule, retaining the current live limit unless the low-solar bypass applies.
For bounded optimizer commands, feedback stops at the actual schedule end if
the requested window is longer; a renewed command resumes tracking.

For temporary diagnostics, INFO logs include `Solplanet export initial decision`,
`Solplanet export decision` and `Solplanet export result`. They show the
requested export power received by the Solplanet coordinator (which may already
have been limited by a network guard), measured and effective PV, the reserve
or buffer, inverter capacity, calculated headroom, bypass status and the proposed
battery limit. The logged headroom ceiling is informational during bypass.
Result entries report the guard-authorized limit and whether a schedule write
was confirmed; they do not prove the inverter physically reached that power.
Decision entries are emitted for fresh, settled readings during an active export.

PowerSync requires the integration's **Replace Schedule Day** and
**Clear Schedule** actions. A force charge/discharge replaces that day's
complete slot list with the temporary slot. `pin` uses the requested charge
power, capped at the configured charge maximum; `pout` uses the live-headroom
discharge limit described above, capped by the requested and configured
discharge maximums. It then selects Custom mode. On restore, PowerSync calls
**Clear Schedule** with `day: all` and selects Self-consumption mode, removing
schedule slots from every day. Update
the Solplanet integration if either action is unavailable.

Temporary charge, discharge, and zero-power hold use the most recent half-hour
boundary. Solplanet's integration restricts a slot to 1–4 whole hours and
disallows crossing midnight. The optimizer refreshes an active hold on its
normal control cycle; verify the inverter's response before relying on a
temporary schedule.

The classic dashboard provides an editable custom duration and finish-at controls too. A request or countdown confirms command handling; fresh battery/grid telemetry is needed to establish the physical result. Safety limits, power limits, and restoration rules still apply.

The optimiser plan's **Current control** follows the live battery command shown in **Battery controls**, including who requested it, its remaining time, and whether acknowledgement or restoration is pending. It can update between plan calculations. A discharge request is shown as a request; use measured battery and grid power to confirm export.

<a id="minimum-battery-export-price"></a>

## Minimum battery export price and Solar Export


### Behavior

Set **Minimum battery export price** in PowerSync's Optimization options to
the lowest real feed-in price at which the optimizer may intentionally export
stored battery energy. The UI and API use c/kWh; persisted configuration uses
currency units/kWh. A value of 30 means 30c/kWh, with equality permitted.
Zero disables the additional floor and preserves existing tariff policies.
Other reserve, economic, site-limit, ownership, and monitoring checks still apply.

This setting does not prevent the battery supplying household loads or natural
solar export. It is an optimizer policy, not a physical zero-export guarantee
or a restriction on user-owned manual force controls or external controllers.

For solar diversion below the battery floor, enable Profit Maximisation and
disable Chip Mode. Chip Mode independently suppresses below-threshold solar
prices. Profit Max Solar Export also requires a supported charge-hold adapter,
a finite positive export limit, and sufficient cheaper reachable replenishment.
Charge By Time requires that replenishment to fit before its deadline.

Example: with a 30c battery floor, 9c solar now and 3c solar later, PowerSync can
hold battery charging and export the current solar surplus, then release the
hold and charge from cheaper later solar. Stored battery export below 30c is
blocked. A shrinking solar forecast or deadline can remove the hold. Prices
above the floor permit battery export but do not force it.

### Diagnostic status

The Current Action sensor (`sensor.power_sync_optimization_status`) and API
include `battery_export_price_policy`, containing the configured minimum,
evaluated price in c/kWh, whether that price passes the floor, and its reason.
`disabled` means this additional floor is off; passing it does not imply that
all other export checks passed or that an inverter accepted a command.
The separate `profit_max_solar_export` section explains solar eligibility and
hold state. Prices are evaluated from the coordinator's available tariff
snapshot, not independent live hardware telemetry.

<a id="powerwall-calibration-delay"></a>

## Powerwall calibration deferral

Paired Tesla systems expose a whole-hour calibration-delay action and a separate gateway status read. This requests a deferral; it does not cancel calibration, force a discharge, or clear PowerSync's calibration alert or optimiser guard.

The controls offer 1, 2, 3, 6, 12 and 24 hours. Home Assistant actions also accept other positive whole hours within the protocol's unsigned 32-bit range. Firmware may reject a requested duration. Before sending, PowerSync requires a fresh typed status response with an available deferral allowance. A missing or unimplemented status disables the selector; it does not establish that the delay command itself is unsupported.

### Home Assistant

- `power_sync.powerwall_get_battery_calibration_delay_status` returns the gateway's remaining deferrals, maximum deferrals and delay remaining in seconds.
- `power_sync.powerwall_delay_battery_calibration` accepts `delay_hours`, optional `entry_id` and optional `request_id`. Specify the entry when multiple entries exist. Reuse the same request ID when checking an uncertain request; never generate a new ID automatically to retry it.
- The action's hour selector is available in Developer Tools → Actions. PowerSync Mobile exposes it on Tesla controls for HA connections.
- Authenticated mobile endpoint: `GET`/`POST /api/power_sync/powerwall/calibration_delay`; POST requires integer `delay_hours` and a unique ASCII `request_id`.
- Monitoring Mode permits status reads. Automated writes are blocked while Monitoring Mode is enabled; monitoring-only battery connections always block writes.

### Cloud and mobile

Paired Tesla sites expose **Calibration delay** on Controls. Select hours, inspect the reported allowance, then explicitly press **Delay calibration**. **Refresh status** is read-only. Cloud uses the signed Tesla relay and needs internet; HA uses the paired gateway on the LAN.

`GET /v1/dashboard/:siteId/calibration-delay` reads status. `POST` accepts `{ "delay_hours": 1, "request_id": "unique-intent-id" }`. The command shares Force ownership and pairing checks; stop an active Force operation and allow its restoration to finish first. Calibration deferral is intentionally not scheduled or automatically retried because a request may consume a finite gateway allowance.

A typed acknowledgement is shown separately from gateway status. Acknowledgement alone does not prove that a calibration was deferred. There is no Fleet/tariff fallback or documented cancel command. Durable request records prevent replay of uncertain commands, and short signature fences prevent a later calibration-delay request from overtaking an uncertain signed request. Cloud also fences subsequent Force acquisitions. HA retains uncertain records and fails closed if its bounded journal is full.

### Evidence and firmware limits

When Tesla reports a local `BatteryCalibration` alert, PowerSync marks **Calibration Active** and pauses automatic battery charge/export control. `CalibrationRequested` is only a request: some gateways keep it raised for days while still following commands, while others take over straight away and drain the battery against charge commands. PowerSync therefore pauses on `CalibrationRequested` only after Tesla overrides PowerSync for three minutes while grid connected: the battery discharges more than 1 kW while PowerSync's force charge or Hold SoC is active, or it stays idle (charging under 0.5 kW) below 95% during a force charge with grid charging allowed, as in Tesla's "resting" phase. That pause ends when the alert clears, when the battery has drained to 20% or below and refilled to 98%, after 72 hours, or when you run **Refresh Calibration**. Missing alert data does not confirm that calibration has ended: the pause remains until three consecutive valid alert readings contain neither alert.

During a calibration the gateway discharges the battery on its own and exports whatever the site does not use. When Solar Surplus EV charging is on, PowerSync offers that discharge to the EV instead, lifting the Solar Surplus battery floors because they cannot protect the battery while Tesla drains it. The Solar Surplus export limit still applies: if exporting is worth more than the limit, the discharge is exported. The EV can only take energy that is actually being exported, so this never imports from the grid to charge the car. Normal floors return when the calibration alert clears. A gap in the alert data restarts that confirmation count. **Refresh Calibration** (`power_sync.refresh_calibration`) resumes control during a `CalibrationRequested` pause until that alert clears. It never overrides `BatteryCalibration`.

The native requests are TEG fields 75/77, with typed responses 76/78. Delay is positive integer hours; status reports seconds. Interface details were checked against [Teslemetry aiopowerwall PR 28](https://github.com/Teslemetry/aiopowerwall/pull/28).

[Brett's hardware results in PR 29](https://github.com/Teslemetry/aiopowerwall/pull/29) report that a one-hour delay was acknowledged on PW3 firmware 26.26.4, but its effect could not be verified because the status getter returned `UNIMPLEMENTED`. The owner's read-only test also returned gateway status code 12 (`UNIMPLEMENTED`), so PowerSync disables the delay action on that gateway. No calibration-delay write was sent during PowerSync verification. No physical deferral or allowance reset behavior has been proven.

<a id="tesla-storm-watch-notifications"></a>

## Storm Watch notifications

When Tesla reports that Storm Watch is active, PowerSync creates a Home Assistant
notification and sends a push to registered PowerSync mobile devices. The message
explains that storm protection may charge the Powerwall from the grid or pause
normal battery discharge.

This uses Tesla's current Fleet/Teslemetry status. Turning on the Storm Watch
setting alone does not send an alert. Local gateway readings without cloud Storm
Watch status cannot establish activation.

PowerSync alerts once when activation is observed, including when the first
reading after Home Assistant starts is already active. Repeated readings and
integration reloads do not repeat the notification. Missing or invalid readings
do not clear or rearm it. When Tesla explicitly reports protection inactive,
PowerSync dismisses the Home Assistant notification and can alert on the next
activation. A Home Assistant restart can alert again if protection is still active.

The notification reports Tesla's status. It does not change Storm Watch, battery
settings or the optimiser plan, and does not confirm battery power flow. Check
Battery Power and Grid Power for measured charging or discharging.

Update through HACS and restart Home Assistant to receive these notifications.

## Learning battery round-trip efficiency

Round-trip efficiency is the energy returned by the battery divided by the energy
used to charge it. At 80%, each 10 kWh charged returns about 8 kWh. Compare a
complete cycle that returns to the same charge level; energy still stored at the
end is not a loss.

**Learn battery efficiency** uses measured battery power and charge level. A
cycle can charge to 100%, discharge to 0%, or keep moving without a quiet pause.
Its measurement starts and finishes at a charge level away from those limits.
Missing or stale measurements, changed battery configuration and contradictory
power/charge-level readings invalidate the unfinished cycle. After a long cycle is
discarded, the next measurement starts at the middle of that cycle's charge range,
which a normal daily pattern passes through again, rather than at an overnight
reserve level that later days may stay just above. Learning does not
send battery commands or change your charge limits to collect evidence.

The plan distinguishes the **measured estimate** from the **planning efficiency**.
The estimate needs at least five valid cycles over three days and enough measured
energy before it can affect planning. Until then, Home Assistant uses its 84.64%
assumption. Once sufficient evidence exists, the planning value moves gradually;
it can differ from the measured estimate. Higher measured efficiency does not
relax the optimizer's conservative arbitrage margin.

### Overnight battery loss

A battery also uses some energy to run itself. When it supplies a small load for
hours, that loss is larger than the round-trip efficiency suggests, and the
battery can run out before sunrise. **Learn battery efficiency** measures this
from steady, low-power discharge of at least three hours. After five nights
within 30 days, plans keep enough extra charge to cover it before selling. The
allowance reaches its full size after seven nights and is limited to the lower of
0.3 kW and 2% of battery capacity per hour. Expect less evening export on
batteries with a noticeable loss.

The forecast home use, planned battery power and commands do not include this
loss; the planned charge level does. The `overnight_loss` value in the Battery
Power Forecast sensor's `efficiency_learning` attribute shows the nights
measured, the measured loss and the loss used in the plan.

Accepted cycles are retained for 30 days. Home Assistant can resume an unfinished
cycle after a quick restart when the next fresh battery reading arrives within
15 minutes of the last saved reading and the battery configuration still matches.
Longer telemetry gaps start a new measurement. Disabling learning returns
planning to the default assumption.
The Battery Power Forecast sensor's `efficiency_learning` attributes show cycle
counts, evidence confidence and the reason the most recent incomplete cycle was
rejected.
