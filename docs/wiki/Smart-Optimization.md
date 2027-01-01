# Smart Optimization

Smart Optimization is PowerSync's built-in LP battery scheduler. It plans charge,
discharge, export, and self-consumption actions from electricity prices, solar
forecast, household load forecast, battery limits, and configured reserve floors.

Solar forecasting via Solcast or Open-Meteo Solar Forecast should be configured
for accurate schedules.

## Plan updates

The dashboard keeps the last completed plan during a routine refresh. When you select Standard, Profit Max, or Cost Neutral, the dashboard shows the replacement plan as queued or calculating. Actions for the newly selected mode appear after the full calculation finishes, including any reserve adjustment. The current battery control remains visible while the replacement is calculated.

For Tesla Powerwall, changing the control method first restores the previous session. Once cleanup succeeds, its optimizer commitment and current-control status are cleared before replanning. If restoration cannot be confirmed, PowerSync retains the pending session and refuses the method change.

On Tesla Powerwall charges that run through a Tesla tariff, a charge that has started runs for at least 20 minutes if a new plan still charges within two hours at the same or a higher price. It stops sooner when the price rises, or for a charge limit, blackout time, demand window, planned export or battery preservation for a scheduled car charge. Local Powerwall control follows each new plan at once.

If Tesla confirms a force discharge on that route but the battery has not discharged after about 5 minutes, PowerSync sends one notification. It does not send the command again.

## Planned power ranges

The dashboard groups consecutive slots with the same action into one window.
When their planned power varies, the window shows the lowest and highest rates,
for example **100 W–5.0 kW**. A single rate means all slots round to that displayed
rate. The range describes the plan; it does not establish measured output.

## Sungrow optimizer export targets

On Sungrow SH Modbus systems, optimizer export power is a grid-export target.
PowerSync applies the separate export limit while leaving battery power available
to serve the house. This also covers small Cost Neutral export slots when Spread
Export is off. Temporary limits are restored when export control ends. Native
iHomeManager uses its own dispatch route; manual force-discharge power remains a
battery-output setting.

### Tesla battery output and native site limits

Paired Tesla gateways offer two separate advanced controls in **Controls → Battery output and site limits**. In the Home Assistant dashboard, select **Read control state** to load them. Availability depends on pairing, gateway responses and current control ownership.

| Control | Meaning | Lifetime |
| --- | --- | --- |
| Fixed battery power | Signed whole watts: positive discharges; negative charges | A timed window using short renewable commands |
| Native site limits | Non-negative whole watts for maximum grid import and export | Persistent until explicitly changed |

With 5,000 W household load and 1,000 W solar, a fixed 1,800 W battery output leaves 2,200 W grid import. The existing Force Discharge export target of 1,800 W instead requests enough battery output to supply the home and export 1,800 W. Choose the quantity you intend to control.

A fixed target is refused if it cannot fit current permissions, reserve, telemetry, battery or site limits. If a renewal becomes infeasible, PowerSync stops the target and resumes normal battery operation. It does not silently reduce the target or substitute tariff control. Zero-watt hold is unavailable. Signed-command and cleanup windows can shorten the usable time; very short requests may be refused. Restart recovery releases a previous command instead of replaying it. Replacing an active fixed target requires explicit confirmation; stop legacy Force controls separately first.

For persistent limits, **zero is a hard limit**. Blank fields stay unchanged. These settings are separate from export permission and permission to charge from the grid. Stopping a timed action does not restore persistent limits. Before increasing a limit, a Home Assistant administrator must record the permitted installation/network maximum, its document reference and approval date. This records an owner-attested software bound; applying a native limit is a separate action. A saved previous value does not establish permission to increase a limit.

PowerSync checks the latest gateway configuration before writing, preserves unrelated settings and reads the configuration back independently. An uncertain write stays blocked until **Check unresolved write** obtains matching readback after the command acceptance window. Restoring a saved limit requires that it is still PowerSync's value and that any increase remains approved. Missing or unrecognised previous values cannot be restored as an assumed unlimited setting. To remove a limit, tick **Remove import limit** or **Remove export limit** and confirm the warning; do this only if your network approval allows it. PowerSync then plans with its own **Maximum grid import** and **Maximum grid export** settings, if set. Fixed battery power targets still need an import limit to check against, and exporting ones an export limit, so set those if you use them. After re-pairing, administrator confirmation of a fresh baseline archives the old approval without applying a gateway setting.

The optimiser, managed EV admission and runtime controls consume the most restrictive applicable recorded bounds, including zero. Existing manual EV charging commands retain their own control policy. A gateway acknowledgement or configuration readback does not prove measured tracking or physical enforcement; the advanced controls report that distinction. Other independently configured controllers can still interfere.

For Home Assistant scripts, use `power_sync.dispatch_battery_power`, `power_sync.stop_battery_dispatch` and `power_sync.set_native_site_limits`. New starts require a unique request ID and the latest control revision; native writes also require the current configuration and approval revisions. Their authenticated status endpoints are `/api/power_sync/powerwall/battery_dispatch` and `/api/power_sync/powerwall/native_site_limits`. Specify `entry_id` when several PowerSync entries exist. Reusing a request ID cannot start another command. Automation editors expose versioned **Fixed battery power** and **Persistent native site limits** actions; these can be combined with notifications. Approval changes require a native-limit rule to be reviewed before it runs again.

### Tesla force-discharge prices

From v2.12.1642, configure **Force-discharge buy price ($/kWh)** and **Force-discharge sell price ($/kWh)** under **Settings > Devices & Services > PowerSync > Configure > Smart Optimization > Site limits & dispatch**. These fields appear only for Tesla Powerwall sites and have moved out of Tesla API connection. Existing saved values are retained.

These are temporary prices sent to Tesla to trigger force discharge for both optimiser and manual sessions. They are not retail/feed-in tariffs or price thresholds for the optimiser's charge/discharge decisions. Changes apply to the next force-discharge session. Force charge continues to use fixed $0/kWh buy and sell prices.

| Control | Default | Allowed values |
| --- | --- | --- |
| Force-discharge buy price ($/kWh) | $0.55/kWh | $0–$99/kWh |
| Force-discharge sell price ($/kWh) | $25.00/kWh | Above the buy price, up to $99/kWh |

## Solcast forecast refreshes

PowerSync processes Solcast's full cached forecast in the background so that
refreshing a plan, including after a manual force command, can keep Home
Assistant responsive on smaller hosts. No forecast settings need to change.

With a Solcast API key entered in PowerSync, restarting Home Assistant or
reloading PowerSync reuses today's saved forecast until the next refresh is due,
so a restart does not use one of Solcast's 10 daily requests. Changing the API
key, rooftop sites or estimate type still fetches a new forecast. The daily
allowance resets at 00:00 UTC.

## Historical charging in the optimizer plan

The dashboard labels measured battery charging as **Solar charge** when recorded
solar generation can cover the charging power and grid import is negligible
(up to 300 W of measurement variation). Mixed grid/solar charging and missing
source readings keep the general **Charge** label. Past activity comes from
measurements, independently of the future optimizer plan.

In the plan card's activity strip, each past block covers 15 minutes and shows
what the battery was doing for most of that time. Short changes inside a block,
such as a brief pause at a price update, do not change its label.

## Enabling Monitoring Mode

When Monitoring Mode is switched on, PowerSync first releases its active battery control and restores any backup reserve temporarily raised for an IDLE or EV preservation hold. The switch stays off if that cleanup cannot be confirmed, retaining the saved reserve for retry. Successful cleanup enables monitoring and blocks subsequent automatic battery commands; it does not confirm that an EV has stopped charging or restore exhausted provider credits.

While Monitoring Mode is on, the **Live status** line in **Smart Optimization settings** says Smart Optimization is planning only and sends no battery commands, rather than calling it running.

On a read-only battery connection, such as Sungrow iHomeManager, Monitoring Mode is always on and the switch refuses to turn off. The Monitoring Mode switch then reports `locked_on: true` and `locked_reason: telemetry_only_connection`, so dashboards can show it as fixed. The same applies on [Tesla Electric's Dynamic Plan](Provider-Tesla-Electric), with `locked_reason: electricity_plan`. Other setups report no lock attributes.

## Planning after a restart

Smart Optimization waits for startup battery restoration before solving. If that restoration is cancelled by a newer control operation, a later optimization cycle retries it automatically. Cancelling a plan refresh does not cancel the shared restoration; unresolved force cleanup still blocks new control.

## Tesla vehicle schedule availability

If a Tesla vehicle goes offline during a schedule read, Smart Optimization keeps replanning the home battery and reading other vehicles. The last confirmed vehicle schedule remains usable only within its existing freshness limits; a failed read does not clear or renew it. PowerSync does not wake the vehicle for these reads.

## Price interval boundaries

## FoxESS EV battery preservation

After manual Force Charge ends, an active EV home-battery-preservation request is applied again on the next eligible optimiser execution. PowerSync clears the earlier `no_discharge` acknowledgement when normal operation is restored, and reports it again only after the new hold succeeds.

## Price interval boundaries

Timestamped tariff rates apply only where their validity period overlaps the current planning horizon. Rates beyond that horizon are ignored until their period enters the plan; they do not replace the current import or export price. A period crossing the end of the horizon is included only for the part that overlaps.

## Stored-energy acquisition cost

PowerSync values measured solar charging at zero acquisition cost, grid charging at its measured cost, and unknown stored energy conservatively from import prices. Discharge reduces the source categories and retained grid cost proportionally.

Timestamped battery measurements are settled once, so repeated plan updates using the same measurement do not replace known solar energy with unknown energy. Updating does not reclassify previously stored unknown energy; missing measurements and long telemetry gaps still retain the conservative valuation.

## AI Plan Explanation

AI Plan Explanation is optional. It turns an existing deterministic Smart
Optimization plan into a homeowner-oriented explanation; it cannot control,
execute, modify, or recommend changes to the optimizer plan, settings, battery,
EV, tariff, or hardware.

### Short explanations and supporting details

The explanation opens with a short headline and four compact answers: **Right now**, **Next**, **Why this plan**, and **Expected outcome**. Every AI provider uses the same brevity limits. Cost comparisons use the supplied plan figures: a higher estimated cost is described as more than the baseline, rather than negative savings. Monitoring-only operation and important forecast limitations stay visible.

### The day ahead

Above those answers, **The day ahead** tells the story of the next 24 hours in two or three sentences, for example: "Amber flags a potential export price spike to $3.50/kWh around 6 pm. The plan charges the battery to 92% by 3 pm, then exports about 10 kWh from 6 to 8 pm. Overall, today is expected to come out $12.94 better than the baseline."

The wording follows how firm a spike is. With Amber, PowerSync passes on Amber's own label for each interval: a **potential** spike is described as potential, and a confirmed one as a spike. Without a label, prices are described as forecast to jump. The story's only dollar figure is the plan's own comparison with the baseline, the same figure as **Expected outcome**, so there is one source of truth rather than an export value that may not obviously match it.

PowerSync works out every fact in the story from the saved plan: price spikes and the export price peak, the main charge and export phases with their battery levels and energy, and the day's lowest and highest battery level. The AI provider only puts these facts into words. It must cite the facts it used, and if its story contains a number or time that is not in those facts, PowerSync replaces it with a plain story built from the same facts. A spike means a price Amber labels as a spike or potential spike, or one far above the day's typical price, not just a higher evening rate. Times read naturally, such as "6 pm" or "from 6 to 8 pm", and a later day shows the weekday, such as "8:30 am Sat". Forecast prices and the plan can still change, so the story describes the current plan, not a guarantee.

Expand **Details** to see the optional timeline. **Forecast windows** stays collapsed separately; opening it shows only each window’s average solar and home-use power. Expand an individual window for its forecast range and, where available, **Five-minute readings**. These are forecast inputs for the saved plan, not proof of battery activity or the cause of a decision.

If a provider returns a valid but overlong answer, PowerSync shows a short **Plan summary** built from the supplied plan facts without another AI request. Invalid or truncated answers retain the previous explanation or show an error. Generate or refresh an explanation after updating to use the new wording; an older cached explanation is still identified as an older plan.

### Gemini availability and diagnostics

PowerSync does not itself require a paid Gemini tier. Gemini
`gemini-3.5-flash-lite` can work with a Gemini API free-tier key when Google
allows that key to use the model and quota is available. Google controls project
and account eligibility, regional availability, model access, quota, and rate
limits, so a free-tier key can still be rejected or rate-limited. PowerSync
cannot promise free-tier access for every Google account, project, or region.

To distinguish a provider eligibility or quota problem from a PowerSync setting,
test the same key directly. This request mirrors the integration's current
Gemini endpoint, API revision, and model. Run it in an empty local directory;
it writes the response headers and body there. Enter the key only at the prompt
so it is not put in shell history, and never post, paste, or share the key.

```sh
read -rsp "Gemini API key: " GEMINI_API_KEY; export GEMINI_API_KEY; printf '\n'
curl --silent --show-error \
  --dump-header gemini-response.headers \
  --output gemini-response.json \
  --write-out 'HTTP status: %{http_code}\n' \
  --request POST 'https://generativelanguage.googleapis.com/v1beta/interactions' \
  --header 'Content-Type: application/json' \
  --header "x-goog-api-key: $GEMINI_API_KEY" \
  --header 'Api-Revision: 2026-05-20' \
  --data '{
    "model": "gemini-3.5-flash-lite",
    "input": "Return only valid JSON: {\"ok\": true}.",
    "store": false,
    "generation_config": {"max_output_tokens": 32},
    "response_format": {
      "type": "text",
      "mime_type": "application/json",
      "schema": {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": false
      }
    }
  }'
unset GEMINI_API_KEY
```

Keep the displayed HTTP status and the exact raw provider response locally as
the provider-error evidence. Before sharing a diagnostic, make a redacted copy
of the headers and response that removes the API key and any account, project,
or request identifiers; do not alter the local original.

### Grok billing

xAI Grok API calls are separately metered. They are not included with an X or
Grok consumer subscription, so use an xAI API account with applicable billing
and usage limits.

## Cost Neutral solar credits

Cost Neutral credits solar export from the final plan before deciding how much
battery export is needed to cover the day's costs. This includes solar surplus
released when an export action prevents battery charging, reducing unnecessary
small battery-export windows. Small exports can still be planned while costs
remain uncovered, and unavoidable surplus solar export remains uncapped.

When ordinary export rates can cover the same daily costs, both planners prefer
the higher-rate slots to use less stored energy. This also applies to full-day
and two-day plans. Solar headroom, export limits and separate daily budgets can
still make some lower-rate exports useful; Cost Neutral is not a battery-life
optimization mode.

### Cost Neutral and Away Mode

Cost Neutral pauses while Away Mode is on. An empty home needs less stored
energy, so the plan runs as Standard and exports down to the export floor
whenever it pays, instead of stopping once the day's costs are covered. The
reserve, Auto-Apply, export limits and Block battery export still apply. Your
Cost Neutral choice stays saved and applies again when you turn Away Mode off.

### Cost Neutral daily target

By default Cost Neutral aims to cover the daily supply charge plus the day's
imports. **Cost Neutral daily target (optional)** replaces the supply charge
with your own dollar amount per day. Leave it blank to keep using the supply
charge. A typical use is a retailer credit you expect to earn: with a $1.64
supply charge and the GloBird ZeroHero $1 credit, a target of $0.64 exports
about $1 less from the battery each day. Each day stands alone, so a missed
credit is not made up the next day. The target only changes planning, not cost
reporting. Set it under Smart Optimization > Core goals, on the dashboard, or
in the app.

## Solver timing and EV charging

Each primary HiGHS solve has a 30-second allowance. It stops early once its
plan is proven to be within half a cent of the best possible plan over the
whole horizon. Command-mode checks and Cost Neutral budget reconciliation can
run additional solves, so a complete cycle can take longer. Reaching the
allowance does not automatically select the backup planner: a feasible
incumbent can still be used after the normal schedule checks.

Cost Neutral plans the current day in 5-minute steps, because that day is
settled against the actions PowerSync actually sends. Later days in the
horizon use the same coarser planning periods as other goals. They are
re-planned in 5-minute steps once they become the current day. This keeps
Cost Neutral plans small enough to finish on slower hosts such as a Raspberry
Pi.

Cost Neutral planning alongside EV charging keeps the limits from available
solar, battery charging power and remaining battery capacity separate.
The optional searches for preferred free charging slots, and for fewer separate
export slots among equal-cost plans, have up to three seconds per attempt and
share a twelve-second allowance across the planning cycle. When a search has no
usable result, the optimizer keeps the primary economic result and runs the
normal schedule checks.

Cycle diagnostics include all solve attempts, including discarded passes, and
identify the selected result and fallback reason.

## Fresh 5-minute prices on slower hosts

Amber prices can change every 5 minutes. On smaller hosts such as Home
Assistant Green or a Raspberry Pi, a full 48-hour plan can take longer than
that, especially with Cost Neutral or EV charging.

A price update that arrives while a plan is still calculating is queued. As
soon as that calculation finishes, PowerSync plans again with the newest
prices instead of skipping the update.

While a full plan is calculating, or when the last one took 20 seconds or
more, PowerSync also re-plans the next two hours of the current plan against
the new live price, usually in well under a second. That short update:

- uses the live price only for the current price interval and keeps the
  forecast for the rest of the two hours;
- ends the two hours at the battery level the full plan expected;
- leaves the planned EV charging unchanged;
- under Cost Neutral, never exports more from the battery than the full plan
  already planned for each 5-minute slot.

The next full plan replaces the short update. If a new price interval starts
while a full plan is calculating, the short update is applied to the finished
plan before its first action is sent. Plans older than an hour are not
updated this way.

The short update is used only with Amber prices. It is skipped while Manual
Control, Controlled Calibration, spread import or export, GloBird ZeroHero or
ZeroCharge allowances, free-import windows, Amber SmartShift or a planned
backup/V2X energy source applies; the full plan decides, as before.


## Core controls

### Enable Smart Optimization

Turns the PowerSync LP scheduler on or off. When disabled, PowerSync keeps the
saved Smart Optimization settings but does not own battery dispatch.

### Minimum discharge level

The software boundary for intentional battery-to-grid export. Natural
self-consumption may continue below this level to the separate hardware backup
reserve. Merely allowing export in a slot does not turn this value into a global
SOC hold or recharge target.

### Auto-apply optimizer reserve

When enabled, the selected minimum discharge level becomes the buffer that the
forecast should retain until the next charging opportunity. For each planned
export window, PowerSync adds the forecast net household load between the end of
the full eligible export window and the next grid or solar charge. The resulting
Calculated Reserve stops intentional export early enough for forecast
self-consumption to finish at the selected buffer.

Auto-Apply never lowers the Calculated Reserve below the selected minimum. It
does not change the hardware backup reserve or force the battery to recharge;
actual unforecast load can still consume the software buffer.

Because Calculated Reserve is one live software floor, only export episodes
that begin on the current local calendar day can raise it. A future-day export
episode is recalculated when that local day begins, so tomorrow's forecast load
cannot block an eligible export today.

Only exports before the battery's next forecast charge count together. After
midnight, this morning's exports are limited by the home load left until solar
or grid charging starts. The coming evening's allowance applies once those
morning exports have finished.

The solver also holds back energy for later home use that would cost more to
import than the export earns. It measures that from your selected minimum and
then uses the higher of the two floors, so the same home load is not held twice.

When a night has more than one export window, the plan lets the floor fall with
the home load still to come, so a later window can go closer to your minimum.
The Calculated Reserve shown is the single floor for the export window in front;
it is recalculated as each window passes.

#### Lower floor before cheap or free charging

On the day of a cheap or free grid-charge window, the Calculated Reserve eases
down in the hours before it, in every optimiser mode. A window is a run of slots
where grid charging is allowed and import is free, or where the plan already
charges from the grid, widened to neighbouring slots at the same price or less.
Examples are a GloBird ZeroHero free window or an Amber midday price dip.

- **How low:** what the window can refill. PowerSync takes the battery's charge
  limit for the length of the window after losses, from the grid alone with no
  solar, and subtracts it from the refill target. The target is 100%, or the
  **Grid charge SoC cap** when one is set. A 5% margin is added. Before the
  window, the forecast home load still to come is added on top. For example, a
  20 kWh battery charging at 5 kW in a 3-hour window can refill from about 34%,
  so it may export down to that just before the window opens.
- **Limits:** the eased floor is never below **Minimum discharge level** or the
  hardware reserve, never above the normal Calculated Reserve, and only applies
  from midnight on the window's own day. The evening before keeps the normal
  overnight floor.
- **Refill check:** PowerSync plans the day both ways. The eased plan is used
  only if it still reaches the refill target by the end of the window, within
  2%. Otherwise the normal floor stays.
- **Back to normal:** the normal Calculated Reserve applies again from the start
  of the window. If a forecast cheap period disappears, the next plan uses the
  normal floor.

The live export guard follows the eased floor for those slots, including the
software floor PowerSync enforces on SAJ H2. The dashboard's **Reserve details**
shows **Floor before cheap charging** with the lowest eased floor and when it
ends. The Current Action sensor's `reserve_visibility.pre_refill_export_floor`
attribute carries the same values.

### Hardware backup reserve

Set this to match the backup reserve currently set in your battery
manufacturer's app. Saving it in PowerSync does not change the battery's own
setting. To make the battery stop powering the house at a different level, change
the reserve in the manufacturer's app first, then enter the same value here.
PowerSync uses this value when it restores the reserve after temporary hold or
force-control modes.

For Tesla sites, restoration also requires the normal tariff upload to verify.
If an upload is throttled or a setting cannot be confirmed, PowerSync retains
cleanup for retry. After a restart, Smart Optimization waits for that cleanup
to finish; a 30-second startup warning means that optimisation attempt was
skipped while restoration remains pending. Tesla/Teslemetry cooldowns still apply.

### Reserve details and current export guard

The dashboard's **Reserve details** separates the manual minimum, forecast recommendation, active software export floor, and hardware reserve saved baseline. It also shows whether Auto-Apply is enabled and whether the forecast recommendation is current, stale, or unavailable. The hardware baseline is shown only when its provenance identifies a saved user reserve, an explicit hardware reserve setting, or a trusted battery reading. A software-floor fallback or unverified reading remains **Unknown**. The saved baseline does not establish the battery's current hardware reserve.

When the controller evaluates a reserve guard for the current plan and slot, the dashboard explains the result: `blocked` means the reserve guard prevented the requested export or full interval; `limited` means it shortened export to a positive reserve-safe duration; `unknown` means the inputs could not establish a safe duration. An unknown result does not establish that the reserve was reached. The explanation shows evidence relevant to that result; duration limits show both requested and allowed time.

Control outcomes describe command returns separately from the guard decision. An accepted self-consumption or shorter export command does not verify the battery's physical mode or power. If restoration is unconfirmed, export may still be active. The explanation uses existing controller evidence without extra hardware readbacks, applies only to the current plan and slot, and disappears when that evidence expires or is superseded. This transient explanation retains no history of reserve stops. An absent explanation establishes no reserve outcome.

The Home Assistant **Current Action** sensor exposes two additive attributes: `reserve_visibility` contains these separate reserve percentages, hardware-baseline source and quality, Auto-Apply status, and forecast freshness; `export_reserve_decision` contains the current guard status, reason, evaluation and slot times, available SOC and duration evidence, and control outcome. `export_reserve_decision` is `null` when no matching current decision is available, including stale plans, disabled optimization, monitoring mode, or active external controls. These attributes do not change the sensor's current-action state.

When a planned charge or export is not applied because the battery command was refused, the **Current Action** sensor also has a `command_failure` attribute with the refused `command` (`force_charge` or `force_discharge`), a `reason` (`gateway_unreachable`, `ev_headroom_reserved`, `monitoring_mode` or `command_failed`), the error `message`, and the time `at`. It is reported only while the plan still asks for that action, clears after the next successful command, and is `null` otherwise. The dashboard plan card shows the same information as a **Charge blocked** or **Export blocked** chip.

### Timed manual controls in the Action Plan

When an external PowerSync control is active — Force Charge, Force Discharge,
Hold SoC, or timed Self-Consumption — Smart Optimization immediately rebuilds
the forward plan. The control is fixed for the slots covered by its timer, its
effect on forecast battery SOC is included, and the remaining horizon is then
optimized from that projected state. Canceling, replacing, extending, or
expiring the control triggers another plan rebuild.

The Action Plan/API labels these slots with `control_source: manual`, the
specific `control_action`, and `action_reason: manual_control_projection`.
These fields describe planned projection, not a new hardware acknowledgement;
the existing force-control state and device telemetry remain the evidence of
what the battery actually accepted. Monitoring-only connection methods remain
write-free.

During a manual Powerwall discharge with a known site export limit, the plan
fills that limit from surplus solar first. The battery adds only what solar
leaves unused, and solar above the limit is planned as battery charging, so the
charge level can rise while the slot still shows **Export**.

### Powerwall site export limits

For paired Powerwalls, Smart Optimization uses a fresh gateway site export
limit alongside the configured optimizer limit, taking the lower of the two.
This keeps planned export and battery SOC consistent when surplus solar exceeds
the site's export allowance. The effective gateway limit does not overwrite
your saved settings, and command acceptance still requires separate power
readings to establish what the battery actually did.

When solar alone fills that limit during a planned high-price export window,
the plan stays in **Export** instead of switching to self-consumption, where a
Powerwall stores solar before selling it. Solar fills the limit and only the
excess charges the battery. These slots have the action reason
`solar_fills_export_limit`.

This applies to tariff control, above your reserve, and only when the
Powerwall's own site export limit is set and is not higher than PowerSync's
**Maximum grid export**. Under tariff control, PowerSync's setting alone cannot stop
the battery from exporting faster than the limit.

If your network or inverter enforces the limit and the Powerwall has none set,
turn on **Export limit is enforced by my network or inverter** under
Configure → Smart Optimization → Site limits & dispatch, or in the PowerSync
dashboard's Smart Optimization settings, next to **Maximum grid export**. It is
not in the mobile app yet. It is off by default, and it only appears when PowerSync cannot find a
Powerwall limit that already covers your setting. Turn it on only if something
outside PowerSync really holds export to that value: if not, the battery can
export above it.

### Powerwall export at low SOC

At or below **20% usable SOC**, optimiser-planned Powerwall export uses tariff
forcing, including when **Local V1R** is selected. Your configured reserve floor,
export permission and site export limits still apply. This is a control-route
change, not a new 20% reserve floor.

If a local export crosses 20%, PowerSync releases local control and requests a
fresh plan that accounts for tariff forcing without a precise kW target. The
tariff action retains its route until restored. Manual kW requests keep their
existing behaviour. Battery Mode shows the tariff control path and
`low_usable_soc_export` reason; Battery Power and Grid Power show the measured
result.

### Allow optimiser to charge from grid

When enabled, Smart Optimization may plan forced battery charging from grid
import when prices make it worthwhile. When disabled, Charge By Time cannot force
grid charging, but solar surplus can still charge the battery naturally.

This is not the Powerwall **Grid Charging** switch. That switch is Tesla's own
charge-from-grid setting, shown under Powerwall settings as **Powerwall grid
charging**. The optimiser setting decides whether PowerSync plans grid charging.

For paired Powerwalls using Local V1R or Automatic control's native tariff
route, an authorised optimiser charge can temporarily enable Tesla's
charge-from-grid setting. PowerSync verifies it before charging and restores the original setting
afterward, including after a restart. Disabling Tesla grid charging again during
the action stops this control; PowerSync does not repeatedly enable it.
Manual V1R requests do not gain this optimiser permission. If a native setting
write or restoration is uncertain, PowerSync retains its recovery record and
retries cleanup without restarting charging.

After native Max discharge, recovery does not rewrite a Grid Export preference
that was already `battery_ok` before the action. An unavailable reading of that
unchanged preference does not block cleanup; settings changed by the action
still need restoration evidence, and physical settling must finish before
PowerSync releases the session.

If scheduled native Powerwall discharge cannot start because the gateway's
Grid Export preference cannot be confirmed, Home Assistant shows a
**Powerwall discharge blocked** notification. Registered PowerSync mobile
devices also receive a push. Repeated retries share one alert, which clears
when a later native discharge passes the admission check.

Scheduled native charging refusals caused by gateway/site-limit readings,
grid-charging permission or charging configuration also create a
**Powerwall charging blocked** notification and a push to registered mobile
devices. Retries share one alert, and changed reasons update the Home Assistant
message without another push. Charging and discharge alerts clear independently
when their respective admission check succeeds. Routine SOC-limit and EV or
ownership deferrals do not generate charging alerts.

Automatic control retries an incomplete local reading once and refreshes local
telemetry after slow configuration reads before submitting a command. SOC and
power readings must still be complete and no more than five seconds old; cloud
or cached SOC does not substitute for missing local evidence.

### GloBird ZeroHero and ZeroCharge

GloBird ZeroHero terms vary by account and start date. Select the preset that
matches your written GloBird plan, such as `ZeroHero Jul 2026`, `previous
3-hour`, `legacy 2-hour`, or `custom / account-specific`. PowerSync does not
auto-migrate existing saved ZeroHero settings.

Base import and feed-in rates still come from the Tesla tariff or PowerSync
custom tariff. ZeroHero Super Export is modeled separately as a capped export
top-up, and ZeroCharge is modeled separately as a free-import window. GloBird
calls ZeroCharge's 50 kWh a day a fair-use guide, not a cap, so every kWh in the
window is free and PowerSync never stops charging at it.
If your tariff already shows the Super Export rate across the evening window,
PowerSync still pays it only on the daily bucket (for example 15 kWh). Window
export beyond the bucket is valued at the tariff's feed-in rate just before the
window (or just after it, else 0c).
For Jul 2026 terms this means a 12:00-15:00 free-import window with a 50 kWh
daily cap, plus the 18:00-21:00 Super Export/no-import window.

### CovaU SolarMax

CovaU is configured as an electricity provider. PowerSync supports the current,
fixture-backed SolarMax products for Ausgrid, Endeavour Energy, Essential
Energy, Energex and SA Power Networks. Postcode filters the candidates; setup
still requires confirmation of the exact distributor and AER plan ID.

The selected public AER/CDR plan response and normalized tariff are cached as an
immutable snapshot. A withdrawn plan is never silently replaced with a
successor. If a public plan is unavailable or account-specific, setup provides a
validated manual stepped-tariff fallback.

SolarMax allowances are settled from measured PCC energy, not from the
optimizer schedule. Select cumulative `total_increasing` import and export
energy sensors where possible. Lifetime and daily sensors both work; a daily
sensor's reset outside the quota window keeps the allowance verified. Power-integrated estimates are accepted only
while telemetry remains continuous, allowing gaps of up to 10 minutes. A longer
telemetry gap or a first setup without a
valid tariff-day baseline marks quota confidence unknown and disables quota
bonus optimization until the next reset.

CovaU tariff windows follow the Home Assistant timezone, including daylight
saving. For example, an advertised `11:00-14:00` South Australian window
remains `11:00-14:00` in Adelaide rather than being shifted by the public CDR
record's `AEST` token. Current price sensors show the effective marginal price,
and the CovaU sensors/API expose cap, settled, remaining and planned quota
values explicitly in kWh.

## Network export limits / Flexible Exports

Flexible Exports is a separate network constraint, not an electricity provider.
PowerSync reads a limit exposed by already-certified site equipment through Home
Assistant. It does not implement IEEE 2030.5, certificates, NEPKI registration,
SAPN onboarding or DERControl writes, and it must not be described as a
CSIP-AUS-certified client.

The default mode is **Off**, which preserves existing behavior. **Monitoring**
shows the envelope and suppresses intentional PowerSync export. This release is
monitoring-only while the required seven-day SAPN site soak and staged
fallback/recovery replay are completed. The tested **Active** implementation is
held behind a runtime release gate and cannot be selected or armed.

When Active is enabled in a later release, it will remain an explicit opt-in and
will arm only after a fresh post-subscription update, trusted non-template
entity provenance, a site-approved fallback, fresh PCC telemetry, whole-site
DER coverage attestation, and a safe site phase/scope combination.

Active enforcement uses the lower of the existing static export cap and the
valid live envelope. Invalid or missing live data uses the approved fallback; a
missing fallback fails closed to 0 W. The runtime guard also reserves at least
250 W or 5% of the effective limit and accounts for unmanaged PCC export before
allowing a battery export command. A source fault, stale PCC value, overshoot or
failed stop command disables intentional export and remains visible in Home
Assistant and the mobile app.

There is no writable network-limit, override or bypass endpoint. The certified
controller remains authoritative and must continue enforcing the connection
agreement when Home Assistant or PowerSync is offline.

## Advanced optimizer controls

Advanced controls change the LP solver's decision boundaries. Leave them at their
defaults unless you want a hard rule that overrides the optimiser's whole-plan
economics.

### Maximum grid charge price

Sets a hard import-price ceiling for forced grid battery charging. For example,
`30c/kWh` means Smart Optimization will not plan forced grid charging in slots
above `30c/kWh`, even if Profit Max or a later high-price period would otherwise
make that charge look worthwhile.

Set this to `0` to disable the price ceiling. The limit only applies to forced
grid charging; solar surplus can still charge the battery.

### Grid charge blackout windows

In **Smart Optimization → Grid charging**, set **Grid charge
blackout windows** to the daily times when PowerSync should block forced grid
charging. Times use the site's local clock. For example, to allow grid charging
from midnight to 6 am, enable **Allow optimiser to charge from grid** and paste this range.

```json
[{"start":"06:00","end":"00:00"}]
```

Solar can still charge the battery during a blackout. Charge By Time respects
the blackout when planning how much energy to store before its deadline.

### Grid charge SOC cap

Limits forced grid charging once the forecast battery SOC reaches the configured
cap. For example, `80%` lets the optimiser top up from grid when needed but stops
grid top-up above `80%`.

This is not the same as the Charge By Time target SOC or the hardware backup
reserve. The cap limits grid top-up; it does not stop solar from filling the
battery above the cap, and it does not change the battery's outage reserve.

### Import/export and spread controls

The maximum grid import/export, spread import/export, No Idle, and auto-applied
reserve controls are also advanced settings because they change solver limits or
the final physical trajectory. They are grouped with the grid-charge price and SOC
cap in the mobile app.

## Stored battery energy cost

PowerSync retains the measured solar and grid origin of stored battery energy
across optimization runs, including closely spaced price updates. Measured
charging is accounted for before the battery level is reconciled, so the same
charge is not also treated as energy of unknown origin when valuing exports.
Energy present before tracking begins or added during a telemetry gap remains
unknown and is valued conservatively. Updating does not reconstruct the origin
of energy already stored as unknown; that portion reduces as the battery discharges.

## Profit Max

Profit Max makes the optimizer more willing to export stored energy for profit
instead of holding battery charge for later use. It does this by lowering the
value assigned to ending the forecast horizon with a high battery SOC.

Profit Max does not, by itself, force the battery to be full by a deadline. Use
Charge By Time for that behavior.

Profit Max uses the same reserve model as normal Smart Optimization: intentional
export stops at the active optimizer reserve, while later household
self-consumption may continue to the hardware reserve. Profit Max by itself does
not add a hidden home-load bridge or require an overnight top-up. When Auto-Apply
Optimizer Reserve is enabled, its explicit forecast bridge raises only the
intentional-export floor. Grid charging is scheduled only when the modeled tariff
value, efficiency, limits, and future load/export value make it worthwhile.
Profit Max can account for cheaper future battery charging on any tariff.
An export below the estimated cost of stored energy requires enough scheduled
refill from solar or permitted grid charging to replace the export after battery
losses. The active export reserve and site limits still apply.

On systems with a reversible, readable charge-only control, Profit Max can also
defer solar charging during a high feed-in-price interval and export that solar
directly, then replenish the battery from a cheaper, reachable solar or
grid-charge interval later in the 48-hour plan. This is an intrinsic Profit Max
decision, not a separate switch or target SOC.

Forecast solar above a known site export limit can replenish the battery without
forgoing feed-in income, because that portion would otherwise be curtailed.
Profit Max can use this finite portion to fund an earlier solar-export hold,
even when the later feed-in rate is higher. Solar within the export limit keeps
its normal feed-in opportunity cost. This uses the forecast PowerSync receives;
it cannot recover solar potential already clipped out of that forecast or model
a separate hybrid inverter AC conversion limit. Export holds still block all
battery charging, including DC solar above that conversion limit.

The replenishment has to survive the solve, not just the estimate. A hold is
selected before the plan is built, from the charge capacity each later interval
could physically absorb, and on a charge-capacity-constrained day the rest of
the plan may already need that capacity. PowerSync therefore re-checks every
hold against the plan it actually produced: if the plan grid-charges later in
the horizon at more than the feed-in price the hold was selling at, that hold is
released and the plan is re-solved without it. Released holds are reported as
`profit_max_solar_export.capability.post_solve_revision` with reason
`grid_replenishment_costlier_than_export`, and holds whose feed-in price still
beats the plan's own grid-charge cost are kept.

PowerSync also compares the resulting plan with one that allows solar charging
while keeping the same reserves, limits, schedules, and provider restrictions.
If storing solar gives a better overall result, the discretionary solar-export
holds are removed. This catches cheaper solar replenishment that arrives too
late for an earlier valuable battery-use period. Profitable direct-solar export
remains available; Profit Max still does not guarantee a full battery by a
deadline. The comparison is exposed under
`profit_max_solar_export.capability.post_solve_comparison` with reason
`unheld_plan_has_better_objective` when it removes holds.

When using the configured optimizer reserve, PowerSync can also release the
current hold if both plans reach the Charge By Time target at the same modeled
value and storing solar now makes progress toward that target. The comparison
reports `equivalent_plan_charges_earlier` when it makes this choice.

The supported control paths are Sigenergy Modbus, Sungrow SH Modbus (including
dual-inverter systems), FoxESS Modbus/entity/cloud variants with authoritative
charge-limit readback, SolaX Modbus entities, Fronius Reserva/GEN24 Block
Charging, and Neovolt No Battery Charge. Availability is checked for the actual
configured variant on every plan and again before control. A supported family
therefore remains on normal control when its required entity, device, current
normal value, or verification readback is unavailable. On Sungrow firmware that
rejects a 0 W charge limit, the hold uses the inverter's 10 W minimum instead;
PowerSync treats a 10 W readback as its own hold, never as the normal limit to
restore. PowerSync remembers that rejection for that inverter across restarts,
so later charge and discharge holds send 10 W directly.

A solar-export hold also requires a known finite site export cap. PowerSync
auto-detects one only where the battery connection reports its own limit —
Sigenergy and AlphaESS from their configured export limit, and Fronius
Reserva/GEN24 from the inverter's Export Limit Control soft limit when the
`fronius_modbus` web API is configured and that soft limit is enabled. On every
other path, and on Fronius sites without the soft limit, set **Maximum grid
export** under Smart Optimization → Site limits & dispatch. While it is blank,
`profit_max_solar_export.capability.reason` reads `export_limit_not_configured`,
a repair is raised naming the setting, and every candidate slot falls back to
self-consumption. A deliberate 0 reports `zero_export_site` instead and raises no
repair.

PowerSync persists the exact control path, every target, and each target's normal
value before changing hardware. It verifies all targets before reporting Solar
Export. Any preparation, write, verification, or restoration failure immediately
issues normal restoration and executes ordinary self-consumption; incomplete
cleanup is retried after reload and prevents another hold. Tesla, GoodWe,
AlphaESS, ESY Sunhome, SAJ H2, SolarEdge, Anker Solix, and Custom systems remain
on normal control because their current PowerSync control surfaces do not prove
an independently reversible charge-only hold. Monitoring mode also stays
write-free after cleaning an older hold. Provider charge blocks remain
independent, and Charge By Time still wins: a solar-export hold is not planned
unless its replacement energy is reachable before the configured deadline.

The battery **Connection method** controls which integration owns telemetry and
dispatch. A monitoring-only method never writes, including manual PowerSync
services. Home Assistant-backed methods reuse the selected upstream config entry
instead of opening a parallel Modbus or local API client. When the method is
changed, PowerSync restores any active force or idle state through the old route
before it saves and reloads the new route; a failed restore leaves the previous
method selected.

For Flow Power users, Profit Max still unlocks the Flow Power Happy Hour export
window behavior: battery export is allowed during the configured Happy Hour
export period when the plan is profitable. Other providers rely on their export
price signals, export boost, saving session, or plan-specific bonus windows.

## Charge By Time

Charge By Time is an independent Smart Optimization control. When enabled,
PowerSync adds a pre-window SOC target to the LP plan:

- `Charge By Time target time`: local `HH:MM` or compact `HHMM` time.
- `Charge By Time target SOC`: battery SOC target to reach by that time.

The behavior is the same for all electricity providers. If the target time has
already passed in the current optimizer horizon, PowerSync uses the next matching
time in the horizon. The default target is `17:15` and the default target SOC is
`100%`.

Charge By Time only creates a fill-by deadline. It does not make export slots
eligible on its own. Export eligibility still comes from positive export prices,
Flow Power Profit Max Happy Hour behavior, export boost, saving sessions, or
provider-specific bonus windows.

When a lower-FIT slot is still profitable for stored energy and a later
premium export opportunity is reachable, forecast solar surplus in that slot
may refill the battery ahead of the deadline. This exception is solar-only:
grid-import-to-export passthrough remains blocked, and explicit charge or
export blocks still take precedence.

The battery runs the plan through command modes, such as self-consumption,
that can serve more home load from the battery than the raw plan assumed. If
those modes leave the battery short of the target at the deadline, PowerSync
checks the plan again at the charge level those modes can reach. When that check
passes, PowerSync keeps the grid charging and export plan instead of falling back
to self-consumption for the whole horizon. On the Current Action sensor,
`lp_stats.deadline_unmet_after_mode_projection` shows when this happened.

## Spread controls

### Spread export across window

On supported batteries, Smart Optimization spreads planned battery export across
the eligible export window instead of using maximum discharge power immediately.

For FoxESS grid-meter force-discharge control, the command target includes the
final planned whole-site grid export. Forecast solar and household load therefore
do not displace the planned battery-to-grid contribution.

### Spread import across window

On supported batteries, Smart Optimization spreads planned grid charging across
same-price import windows instead of using maximum charge power immediately.

## No Idle mode

For every electricity provider, No Idle mode replaces optimizer idle hold actions
with self-consumption. No Idle takes precedence over Charge By Time, so PowerSync
does not retain an IDLE hold solely to keep the target SOC reachable. As a result,
the battery may miss the configured Charge By Time target when serving forecast
home load leaves too little charging time or headroom. PowerSync can keep a
usable plan for the rest of the day when the solver verifies that plan at a
lower reachable charge level. If the 5-minute plan then lands a fraction of a
percent below that lower level, PowerSync keeps the earlier plan that reached
it rather than dropping to a self-consumption hold without grid charging. The
same applies when the plan's battery modes do not settle within the solver's
passes and the final 5-minute plan lands just short of the Charge By Time
target: PowerSync keeps that plan, including any planned exports and grid
charging, instead of switching to a self-consumption hold. The 24-hour Action Plan and battery-power graph
show those periods as self-consumption and battery-to-home power.

## Controlled Calibration (Tesla Powerwall)

When a Powerwall needs to recalibrate its charge level, the gateway raises
**CalibrationRequested** and later runs its own full discharge and charge at a
time it picks, which can land in a cheap import window. **Controlled
Calibration** (off by default) plans that cycle for you instead. The switch
appears only while Smart Optimization is on, in the dashboard's **Optimiser
settings** card and under **Configuration** on the LP Optimizer device:

1. **Drain.** The plan discharges the battery to 10% before the refill
   starts, spending the energy on household load and, where battery export is
   allowed, on export at the best prices before then.
2. **Refill.** The battery charges to 100% in the cheapest slots in the
   forecast, the same ones the optimizer would charge in: solar (valued at the
   export price it gives up) and grid power where grid charging is allowed. If
   the forecast can't fill the battery, no deadline is set and the plan waits
   for cheaper energy in later forecasts.
3. **Hold.** The battery stays full for one hour, then normal planning resumes.

PowerSync never drains below your hardware backup reserve. If the reserve is
above 10%, the drain stops at the reserve. Your existing export, grid-charging,
price-cap and blackout settings still apply. If they make 10% or 100%
unreachable in the forecast, the plan gets as close as it can rather than
breaking. The cycle only runs while a paired gateway reports the request on
the local network. It stops as soon as Tesla starts its own calibration or
the request clears. The cycle and its planned refill survive a Home Assistant
restart.

Each request gets at most one cycle. Tesla takes over the battery once per
request. After that, or after a controlled cycle, the gateway can keep
CalibrationRequested raised for days while following every command, and
further full cycles don't clear it. PowerSync then shows the request as
lingering (`request_lingering_after_tesla_calibration` or
`request_lingering_after_cycle`) and plans normally. Turning the switch off
and on doesn't start another cycle for the same request. A new request, raised
after the old one clears, gets its own cycle.

The switch's attributes show the current phase (`draining`, `refilling`,
`holding` or `completed`), the planned refill window, and the reason for any
wait. The optimizer API reports the same data under `controlled_calibration`.

## EV charging in the plan

When Smart Schedule EV charging is configured, the optimizer plans the car and
the home battery together against one grid import limit.

The home-load forecast deliberately excludes EV charging, so before this the
optimizer sized battery charge windows against the whole import limit while the
car quietly consumed part of it. The battery was then throttled at runtime to
keep the site under its meter limit and missed its charge target.

Each vehicle with outstanding energy and a charging deadline contributes its
*physical* charging envelope — from now until its deadline, at the charger's
rate. The solver chooses the timing within that envelope, so the car moves to
the cheapest slots that fit alongside the battery rather than simply charging
as early as possible. Multiple vehicles combine into one site demand; per-car
allocation stays with the EV controller, which already shares a site budget
between loadpoints.

Notes:

- **Delivery is a soft target.** If the car cannot physically finish in its
  window, the plan delivers as much as it can and logs the shortfall. It never
  makes the whole solve infeasible.
- **The plan is a ceiling, not a setpoint.** The EV controller may still charge
  below the planned figure for live site conditions, and start/stop stays with
  the EV planner — a stale or missing plan can never strand a plugged-in car at
  zero amps.
- **Solver failure suspends joint EV planning.** The optimizer uses
  self-consumption and reports degraded status until a usable plan is available.
  Independently controlled EV charging retains its existing control rules.
- `ev_charge_w` appears on schedule slots that carry planned EV power.

### EV home-battery preservation status

From v2.12.1495, a rejected or timed-out EV battery-preservation command keeps
the previous executed action instead of reporting `no_discharge` as applied.
PowerSync retries the hold on a later optimizer execution. For FoxESS, this hold
uses Backup mode; an unreachable inverter still needs its connection restored.
An accepted command alone does not prove that battery discharge has stopped.

## App and API fields

Current settings use these keys:

- `profit_max_enabled`
- `charge_by_time_enabled`
- `charge_by_time_target_time`
- `charge_by_time_target_soc`

For compatibility, the settings API still accepts and returns the legacy aliases
`profit_max_target_time` and `profit_max_target_soc`. New clients should use the
`charge_by_time_*` names.

## Migration notes

Existing installations that had Profit Max enabled before the Charge By Time
split are migrated with Charge By Time enabled, preserving the previous fill-by
behavior. Existing target time and target SOC values are copied to the new
Charge By Time settings.

### Minimum automatic explanation interval

In **Settings → Devices & services → PowerSync → Configure → Smart Optimization → AI Plan Explanation**, enable **Automatically refresh explanations** and set **Minimum automatic explanation interval (minutes)**. The interval accepts **5–1440 minutes** and defaults to **5** for existing and new installations; choose **30** to reduce requests when prices change every five minutes.

Automatic requests explain the newest materially changed committed plan after the interval, with a short debounce. Optimizer refreshes and battery controls continue independently. Manual **Refresh Explanation** remains immediate, and an older explanation stays marked stale when the plan changes. Changing AI settings cancels queued automatic work; restarting Home Assistant resets the timer.

## Smart Schedule: learned from your trips

Each car's Smart Schedule is one list in **EV Charging → Smart Schedule**, with no Advanced section:

- **Charge from** is one of:
  - **Any source** (previously **Cheapest**): spare solar first, then grid at or below **Maximum grid price**. The home battery may also be used.
  - **Solar + home battery**: never uses the grid. Spare solar, then the home battery down to **Keep home battery above** (0% means its own backup reserve), then the car waits. Turn on **Use grid after the floor to be ready by departure** to let it use grid under the price limit once the battery reaches the floor.
  - **Solar only**: spare solar only. Never the grid or the home battery.
- With every option, spare solar charges the car whenever it is available (at least 1.5 kW above home use and the export price is within the Solar Surplus limit), even outside the planned windows, so it is used instead of exported.
- **Target** and a **departure time** for each weekday. Departure is the only per-day setting.
- **Maximum grid price** and **Must reach target by departure** (which may buy grid above the limit) apply only when the car may use grid.
- **Learn departure times and target from my trips** is on by default for cars new to Smart Schedule. With learning on, PowerSync updates the target and departure times once a day.

From v2.12.1903, settings saved by earlier versions are converted once to these options. Per-day battery and grid rules, **Minimum battery to start**, **Prefer Solar** and the separate strategy choice no longer exist; anything that changes is listed once in the Home Assistant log. Older app versions keep working, but saving a per-day battery or grid rule from them returns an error asking you to update the app.

PowerSync already records each car's state of charge and home presence for arrival forecasts. It learns from that history as follows, and also shows **Suggested from this car's trips** under the car's plan:

- **Departure times**: the usual time the car first leaves each weekday, from at least three matching days that are within about an hour of each other. The time is rounded down to the quarter hour so the car is ready slightly early, and only offered when it differs from your saved time by 30 minutes or more.
- **No regular trip**: a weekday with a saved departure but no trips over at least three observed days is offered for removal.
- **Target SOC**: your usual daily use (the 80th percentile across at least five trips) plus a 15% reserve, rounded up to 5% and kept between 30% and 100% (50%–100% for a Tesla). Trips that charged while away are ignored.

With learning off, nothing changes until you press **Apply suggestions**.

PowerSync also warns when a car's settings cannot be met. On **Solar + home battery** without grid after the floor, the car can only charge from solar and the home battery above its floor. If even a full home battery cannot lift the car from its usual plug-in level to the target, PowerSync shows the reachable target and offers either **Set target to …%** or **Use grid after the floor**. These choices are never applied automatically.

## Multiple cars sharing one generic charger

In **EV Charging → Shared charger vehicles**, add each car with its SOC sensor and usable battery capacity. Each car keeps its own Smart Schedule target and weekly departure times. Select the car before plugging it in; selecting it restores those saved settings.

Stop charging, unplug the current car and wait for a fresh disconnected charger reading before changing the selection. PowerSync refuses a change while a charger command, charging session or recovery is still active. Vehicle identification is manual. Missing selection or unavailable selected-car SOC blocks Smart Schedule charging rather than borrowing another car's battery percentage.

The configured power meter and connector-status sensor must describe the physical charger. That meter contributes once to EV/Home load accounting whichever car is connected. Existing single-car setups continue to work until shared-charger profiles are configured. Update through HACS and restart Home Assistant to use this feature.
