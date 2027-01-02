# Paired Powerwall charge and export targets

Paired Powerwalls with a reachable LAN gateway use timed local battery control for numeric charge/discharge targets. The Tesla-only Preferred battery control selector chooses the method for Max and optimiser actions, with Tariff as the default for existing and new sites. Charge kW targets battery input. Discharge kW targets grid export, adjusting battery output for current home load and solar. Fresh telemetry, reserves, charging permission, configured power limits and gateway site limits still apply.

From v2.12.1494, an empty gateway telemetry reply is retried once before a control fails. PowerSync reads both live telemetry and gateway limits again; it never uses cached readings or the first attempt's limits to start control. Pairing rejection and connection timeouts still fail immediately. If telemetry or required limits remain unavailable, charge/discharge remains blocked.

## Preferred battery control

The Tesla-only **Preferred battery control** selector is saved per Home Assistant entry and shared with the mobile app. It is available independently of an optimiser subscription; actual controls retain their existing admission checks.

- **Tariff** (default): use the Tesla cloud API for Max and optimiser charge/export. A paired gateway being unreachable does not block tariff control. For a paired gateway that is already available, mode, grid-charging permission and export settings can use a brief signed local write with independent readback, then cloud fallback. This does not wait for local telemetry or acquire local battery control. Reserve and tariff uploads continue through the cloud; no local startup kick is required. Manual settings first finish any active owned force restoration so an older cleanup cannot revert the new setting.
- **Local V1R**: use timed gateway commands capped at 10 kW or a lower learned charge/discharge ceiling. This requires pairing and fails explicitly if local control is unavailable; it does not silently upload a tariff.
- **Automatic**: choose charge and discharge independently using fresh home load, solar, connection limits and available battery power. A multi-Powerwall site can therefore use Local V1R for a modest export and Tariff for charging. Missing or unsafe telemetry selects Tariff, whose own safety checks must still pass. A running native tariff action retains its route until restored. A single gateway reading whose battery, grid, solar and home power do not add up does not change the choice: Automatic keeps the route from the last reading that did, for up to 10 minutes.

### Automatic: fast windows and price flips

Amber prices can change every five minutes, so Automatic now decides by window length as well as power:

- **Short windows run on Local V1R.** When the plan's current charge or export block has 15 minutes or less left, the optimiser sends local watts instead of starting a native tariff action, even on a site that would otherwise need Tariff for full power. Local V1R starts and stops in seconds, but output is capped at the gateway's timed-command limit (normally 10 kW).
- **Sustained windows use Tariff for full power.** A longer block keeps the native tariff route, including the one-off startup command. If a block that started on Local V1R grows past 15 minutes, the next plan hands it to Tariff. A running tariff action keeps its route until it is restored.
- **Local actions follow each new plan.** The 20-minute minimum hold that stops slow tariff actions starting and stopping repeatedly does not apply to Local V1R, so a charge or export stops as soon as a fresh plan says so.
- **Price flips re-plan straight away.** While an optimiser charge or export is running on Local V1R or Automatic, a live Amber price move of 10c/kWh or more against it (import price up during a charge, export value down during an export) starts a new plan immediately instead of waiting for the next five-minute boundary. Explicit Tariff keeps the previous behaviour.
- **Home load does not come out of the export.** From v2.12.1981, when **Maximum discharge power** is too low to cover both the gateway's export limit and the current home load, Automatic exports through Tariff, as Tariff control did before. The gateway then holds export at its site limit while the battery also supplies the home. Automatic's Local V1R commands toward a grid-export target may also draw more than Maximum discharge power to cover home load, up to 10 kW or a lower learned gateway ceiling. A software-only export cap with no lower gateway limit still uses Local V1R, because Tariff cannot hold it. Local V1R keeps Maximum discharge power as a hard battery limit. A fixed battery-output target still keeps it as a limit in every mode.

Tariff stays in use when gateway telemetry is stale, a tariff fallback is pending, export is at low SOC, or the network export guard is turned on.

In Automatic, a gateway failure during a Local V1R action (a missing or unreachable reading, or a command the gateway did not take) keeps Automatic on Tariff for the next hour. Each new failure restarts the hour, and a Tariff charge or export that started in that hour keeps its route until it finishes. This stops a struggling gateway being handed back a local command the moment one reading succeeds. The 0 W battery hold has no Tariff form, so it can be used again after 15 minutes, once the gateway is reporting the battery level. Explicit Local V1R still never falls back to Tariff. Instead, after a gateway failure the optimiser waits 15 minutes before it sends Local V1R again, and Home Assistant shows a notice suggesting Automatic. Manual commands are not held.

If the gateway refuses a local command as not permitted (Powerwall firmware 27.2.0 answers "operation 1770 not granted"; a gateway that reports the command as unimplemented is treated the same), PowerSync stops sending local commands until the gateway firmware changes. If the firmware version cannot be read, the hold lasts 24 hours instead. Automatic uses Tariff and the optimiser sends no commands on explicit Local V1R. Requests that need exact watts, such as a fixed battery output or a set charge or export power, fail straight away with that reason, because a full-rate Tariff charge could exceed a grid-import limit. A Repairs notice explains this. PowerSync remembers the refusal across restarts, including after the notice is dismissed or fixed. On Local V1R the notice has a button that switches Preferred battery control to Automatic. Re-pairing does not fix the refusal, because the gateway still accepts the key for monitoring. After a firmware update PowerSync tries Local V1R again, and the first accepted local command clears the hold and the notice.

From v2.12.2105, optimiser subscribers (a valid subscription or trial) are not held by that refusal. When the gateway refuses a local dispatch as not permitted, PowerSync sends the same signed command through Tesla's cloud (the Fleet `device_command` relay), and keeps using that route for later commands until Home Assistant restarts. Firmware 27.2.0 obeys it only while **Remote Service Access** is on in the Tesla app (Powerwall > Settings > Manage Access). On the cloud route each command is a lease of up to 90 seconds, renewed every 30 seconds, to keep the number of cloud calls down, and each signature is valid for 30 seconds instead of 12. If the gateway refuses the cloud route too, PowerSync shows a Repairs notice asking you to turn on Remote Service Access, uses the normal refusal fallback (Tariff in Automatic), and tries Tesla's cloud again an hour later. If the cloud relay rejects the request before it reaches the gateway, for example because a Teslemetry account is out of credits, PowerSync behaves as it would without the cloud route for that hour. Any other unanswered cloud command is treated as possibly running until its lease has ended. The first cloud command after a local refusal still has a LAN-sized lease, so it is renewed on the LAN cadence. Without a subscription the refusal is handled as described above.

This works with every Tesla connection PowerSync offers, Teslemetry included, and uses PowerSync's own paired key, so nothing extra has to be paired. With Teslemetry, pairing also fills in the gateway's home network address when none is set and Home Assistant can reach it.

Some Powerwall firmware (seen on 27.2.0) refuses Local V1R outright with "operation 1770 not granted", including the request to resume normal operation. From v2.12.2087, a resume refused that way no longer leaves cleanup pending forever. Every local command is a lease of at most 30 seconds, so PowerSync waits until any command the gateway may have accepted has expired and then treats the local action as ended. This also happens after a restart. Automatic can then use Tariff, and switching the preference to Tariff works again. Any other unacknowledged resume still keeps cleanup pending, and a temporary grid-charging change still has to be restored.

During Tariff discharge, Tesla may accept the request to turn grid charging off but omit the setting from its response. PowerSync can verify that grid charging is off directly on the reachable paired gateway before continuing.

Explicit positive kW requests retain local wattage control regardless of this preference. They cannot become unrestricted tariff actions. Local inverter output includes home consumption as well as export, so the same grid-export target may fit the local ceiling at one load and exceed it at another.

For optimiser-planned export at or below **20% usable SOC**, paired Powerwalls use tariff forcing even when **Local V1R** is selected. This changes the actuator, not your reserve floor: reserve, export permission and site-limit checks still apply. Crossing 20% during local export releases the timed command and requests a fresh tariff-compatible plan. The tariff route remains selected until that action is restored, and its original settings are recovered through the normal restart-safe cleanup. No local startup pulse is used for this low-SOC export. Manual kW targets retain their existing behaviour.

Battery Mode reports `control_path: powerwall_native_tariff` and `control_route_reason: low_usable_soc_export` for this route. Tariff forcing cannot hold a precise kW target; the optimiser replans with that capability before starting it. Command acknowledgement remains separate from measured Battery Power and Grid Power.

From v2.12.1563, charge and discharge controls show **Starting charge…** or **Starting discharge…** while a published request awaits acknowledgement. Local V1R publishes that pending status before waiting for the gateway. The duration appears after acknowledgement; measured Battery Power and Grid Power remain the evidence of physical behaviour.

From v2.12.1563, **Restore** and the active charge/discharge button show **Restoring…** while cleanup is pending. A manual Restore request no longer shows a failure solely because Native Max settings have been restored but physical settling is still being checked. PowerSync keeps the recovery record and control ownership until those checks complete; settings or readback failures still report an error.

Changing the preference stops the current force action and confirms restoration before saving. Pending or failed cleanup keeps the previous preference. From v2.12.1515, this also attempts any unfinished cloud settings restore after stopping local dispatch, even when no active force action remains. If Tesla cannot confirm restoration, the change fails and the previous preference remains selected. The optimiser requests a fresh plan; a stopped manual action is not replayed. Mobile reads the saved backend preference and hides the selector when an older backend does not advertise support.

For Custom TOU recovery, PowerSync prepares the configured tariff in the same format used by a normal tariff sync, including its buy and sell schedule. This also applies to unfinished restoration loaded after a restart. Invalid configured tariffs are not uploaded; an available valid baseline is used instead. Other Powerwall settings can remain blocked until the earlier restore succeeds and is confirmed.

Saved Custom TOU schedules, including flat all-day tariffs, are converted to Tesla's current upload format for both normal sync and recovery. Buy and sell prices, weekday ranges and explicit minute boundaries are preserved. A rejected upload still retains the pending restore and blocks a control-method change.

When Automatic selects native tariff charging and **Allow grid charging** is enabled, the optimiser can temporarily enable a known disabled Tesla charge-from-grid setting. It verifies the setting before any startup command or charging tariff, then restores the original value during cleanup, including after restart. Turning Tesla grid charging off again ends the action rather than repeatedly enabling it. Site limits, SOC ceilings, EV demand, Monitoring Mode and demand protection still apply.

## Gateway command limits

The gateway can report a timed-command limit below the combined Powerwall rating. From v2.12.1477, PowerSync learns charge and discharge ceilings independently from an exact matching gateway rejection. It requests normal operation, requires the gateway’s acknowledgement, and permits one retry with fresh safety checks inside the original time window. Later commands and the manual power controls use that ceiling; the configured battery rating is unchanged. An unconfirmed resume blocks further dispatch. Tariff fallback cannot bypass a learned ceiling or enforce a selected kW target.

A four-Powerwall 2 site on firmware 26.34.0 reported a 10 kW timed charging ceiling despite its configured 20 kW combined rating. The reporter demonstrated 10 kW charging and 10 kW grid export. This is evidence for that system, not a universal Powerwall 2 limit or a guarantee for other firmware. Check measured battery and grid power; acknowledgement alone does not prove output.

## Startup kick and tariff control

When Automatic selects the native tariff route, Max charge/discharge and optimiser actions use the existing tariff method for sustained power. When safe, one local startup command requests at most 10 kW for at most 30 seconds. PowerSync immediately releases that command and requires acknowledgement before applying the tariff. It does not renew the startup command or restart the action's finish time. A brief transition in measured power is possible; this does not promise seamless takeover. Explicit Tariff uses the cloud path without acquiring local control.

Tariff control asks Tesla to charge or export through its own operating mode and prices; it does not enforce an exact software watt target. Tesla's site limits remain effective. Numeric targets still require fresh local telemetry. Unfinished local/native restoration, an existing native-control owner, or reserved shared EV charging headroom can still prevent takeover; an unreachable gateway alone cannot.

The startup command is skipped if current battery flow, solar output or net home demand makes it restrictive, or the requested direction is already underway. Numeric targets remain bounded local commands. Unknown or expired site-capacity data cannot authorize a larger native planning envelope; paired local commands remain bounded by 10 kW, lower reported ceilings and current safety limits.

Tariff-routed optimiser plans use tariff capabilities rather than inheriting the local 10 kW ceiling. Exact numeric requests never silently become unrestricted tariff control. Optimiser charge/discharge settings are planning rates, not exact native power ceilings. A rounded planning rating below the reported site rating does not block targetless tariff control. Reserve and charge-cap duration checks use the higher reported/configured rating, so a planned window may be shortened to avoid crossing the software SOC floor.

From v2.12.1486, native discharge temporarily tightens a looser gateway export limit to the configured PowerSync export limit and verifies readback before uploading a forcing tariff. For example, a 10.1 kW gateway limit becomes 10.0 kW during a 10.0 kW software-limited action. A stricter existing gateway limit is retained. PowerSync keeps the temporary limit through physical settling, then restores the captured value only if it still owns that field; external edits are preserved. Failed readback blocks forcing. Grid import limits and conflicting EV ownership can still block native takeover. Tariff-routed Max reports a failed takeover instead of silently starting a capped local command.

A gateway's explicit unset export-limit value can also be tightened to the configured PowerSync cap before native discharge. Missing, invalid or zero export limits still block the action. The original unset value is restored only after the same ownership and physical-settling checks.

From v2.12.1544, Automatic native discharge also supports a gateway and a valid Tesla cloud response that omit the original Grid Export preference. PowerSync first tightens and verifies any required export cap, then explicitly enables battery export through the cloud and requires Tesla's accepted write response before a startup command or forcing tariff. It records that the original preference was unavailable and does not invent one to restore. The accepted export selection remains in place; mode, reserve, tariff and temporary export-limit restoration continue normally. Malformed settings, failed reads and rejected or unconfirmed writes still prevent forcing. An uncertain export write retains recovery ownership across restart. Numeric Local V1R targets remain local.

From v2.12.1488, PowerSync also validates the fresh export-limit snapshot used to capture the restore baseline. Missing, null or malformed capture evidence blocks the action. Invalid saved limits or restoration readback retain cleanup for retry, rather than being treated as an external edit or a completed restore. Sites without a software export cap retain their existing native-limit behavior.

The kick and tariff share one restoration owner and saved settings. Stop, expiry, restart or a changed direction revokes pending forcing writes, releases local dispatch if necessary and restores owned settings. Battery Mode exposes `control_path`, `command_status`, `startup_kick_w` and `handoff_phase`. These describe requests and acknowledgements; Battery Power and Grid Power establish the physical result. Discharge cleanup also waits for fresh power observations before releasing ownership. A repeated optimiser action can move the durable native deadline earlier without another startup command or tariff upload. For a planned export it can also move it later, up to the end of the uploaded tariff window. That window covers the planned export block plus 30 minutes, rounded up to the half hour, while the shorter reserve-safe deadline still stops the export. For a planned charge it can move later in the same way. The charge window covers the planned block plus up to 30 minutes, and the added time stays in slots that cost no more than the block and are outside a demand window. It never extends past the window or revives a session that reached its deadline. A planned charge or export refused only because the previous session is still settling is re-planned as soon as it settles. A one-slot pause in a planned Tariff charge does not stop it when the next slot charges again at the same or a higher price, unless the plan gives that slot to a car. A Local V1R charge also continues through such a pause while a scheduled car charge is preserving the home battery. Restart restores the retained action rather than replaying it.

## Native Max charging (from v2.12.1482)

From v2.12.1482, Home Assistant distinguishes **Max** from a numeric battery-input target. For a manual or automation `force_charge` action, zero or omitted `power_w` requests Tesla-managed maximum charging. An eligible paired system resumes local dispatch, temporarily uses a charging tariff and Time-Based Control, and restores its original tariff, mode and reserve afterwards. No extra enable switch is needed. Max can exceed the optimiser's configured charge planning rate; numeric targets keep local wattage control. The preferred control method now determines the optimiser route; tariff-routed requests retain their energy and reserve checks.

Grid-charging permission, SOC protection, demand protection, Monitoring Mode and other controller ownership still apply. A finite PowerSync import limit permits native Max only when a fresh gateway import limit is no higher. Active or unsettled EV control keeps charging on the local path, where prospective EV demand can be reserved. Max therefore does not bypass a lower software import limit or an EV reservation.

From v2.12.1970, a site with no import limit anywhere is left to its owner. When the gateway reports no site import limit and PowerSync's **Maximum grid import** is unset or 0, native Max charging can run alongside a PowerSync-managed EV session (for example Smart Schedule), and EV start and rate requests are not held back for battery headroom. Set an import limit (for example under **More controls → Site limits**) to have PowerSync share a limit between the battery and the car. A PowerSync-only import limit still needs local control, because Tesla's full-rate charge cannot be held under it. Missing or stale gateway configuration still blocks native Max during EV charging. From v2.12.2088 a retained Solar Surplus or other managed EV reservation no longer refuses a cloud tariff charge on a site with no import limit. From v2.12.2093 this also covers a site whose only limit is the gateway's own site import limit, because the gateway slows battery grid charging to keep the site meter under it, with the car's draw counted. An unreachable gateway or a failed settings read no longer blocks either. The refusal remains only for a limit PowerSync has to hold itself: the Home Power mains limit, or **Maximum grid import** (or a recorded site cap) when the gateway does not report a limit at or below it.

The timed-command ceiling is separate from native charging capability. An owner-authorized PW3 test reached 13.82 kW battery charging with 0.94 kW home load and 14.76 kW grid import, retaining the site's 14.9 kW import limit. The only observed `config.json` changes were mode and reserve; there was no adjustable 10 kW dispatch-limit setting. This demonstrates charging above 10 kW on that site, rather than a universal charge rating.

Native TOU control can take roughly a minute to affect measured power, including after restoring settings. Acknowledgement or restored settings do not prove charging has physically stopped. Keep checking Battery Power and Grid Power. This path relies on Home Assistant for timed restoration; it does not have the short device-side lease used by numeric local dispatch. Its restore journal survives restart, and uncertain cleanup blocks a new control owner. Manual changes are preserved while PowerSync removes the remaining settings it owns.

After restoring settings, PowerSync retains its charging reservation until two fresh, balanced readings show charging has returned to its pre-Max level, allowing a small measurement tolerance. Restart repeats those observations. This prevents an EV controller from reusing capacity while the additional Max charging is still settling.

A local HTTP timeout does not expire a signed gateway command. PowerSync records the actual signature deadline before sending a configuration write and closes that acceptance window before reconciling settings. An uncertain Fleet tariff upload has no equivalent known expiry: it remains pending until its submitted tariff can be reconciled. Elapsed time or an unchanged tariff alone does not authorize a competing controller.

Before native Max captures its restore tariff, PowerSync waits for an earlier price-tariff upload and its readback to finish. New price uploads defer during this handoff, so a PowerSync price refresh cannot replace the saved baseline during acquisition. The original request deadline still applies, and tariffs changed by another controller remain protected.

When an optimiser refresh moves a Native Max stop time, cleanup retains the
original site lease and accepts any deadline inside it. The session, site, pairing
and direction must still match, and the lease cannot change during cleanup. This
also allows an already retained shortened session to recover after restart.

For Amber sites with automatic tariff sync enabled, Native Max cleanup builds a
fresh Amber schedule instead of replaying the prices captured before forcing.
This also repairs retained cleanup on restart when Tesla is still showing a
different old PowerSync force tariff. The configured Amber controller can replace
that temporary tariff under the exact saved site and session owner; historical
prices and force-tariff equality are not prerequisites for its normal upload.
Monitoring Mode and Amber SmartShift retain their existing ownership rules.

The replacement includes the current price, forecast and configured tariff
adjustments. Failed Amber refreshes retain recovery for retry without replaying
old prices. A submitted replacement is saved before sending and confirmed after
upload. If a normal Amber replacement remains unconfirmed, cleanup can build and
retry current prices while fresh readback still shows this session's exact force
tariff or a recognized normal Amber tariff. This also recovers an interrupted
retry after restart. Missing readback, foreign tariffs and uncertain forcing
requests remain pending. Pairing/site ownership, mode/reserve cleanup and physical
settling still apply, and the pending intent is retained until readback confirms
the replacement.

Cloud Max charging has a separate implementation and delivery history. This section describes the Home Assistant control path.

### Keep pairing settings during Native Max recovery

While a Native Max session or its saved cleanup is pending, PowerSync refuses
re-pairing, unpairing and Gateway address changes. Finish **Restore Normal**
before changing those settings. A pairing handshake also checks again before
saving its new key, so a session started during pairing keeps its recovery owner.

This protection prevents losing access to the original cleanup identity. An
expired Native Max **charge** record already stranded by an older pairing can
also recover automatically when its separate, saved site reservation proves
the same owner and fresh readings confirm that cleanup has finished. Mode and
reserve must already be released, the current tariff must be normal, and fresh
battery/grid readings must confirm that forced charging has stopped. This
recovery only releases the saved reservation and record; it sends no battery
commands and does not replay the old settings through the new pairing.

Update through HACS and restart Home Assistant to run startup recovery. Missing
or conflicting site ownership, uncertain writes, remaining forced settings or
unconfirmed physical readings keep recovery pending. Failed readback checks
wait at least 30 seconds before retrying. Discharge recovery retains
its existing pairing checks. If the warning remains, retain the saved record
and seek support; deleting it or pairing again does not prove restoration.

## Grid Charging confirmation for Tariff discharge

### Returning to Tariff after failed Local V1R setup

If Local V1R cannot confirm its temporary grid-charging setting, PowerSync keeps
the original setting for recovery. Selecting **Tariff** first tries normal local
restoration. If local configuration readback remains unavailable, that explicit
selection can recover the saved setting through Tesla's cloud API instead.

Recovery requires acknowledged local resume, expiry of outstanding signed local
writes, and a direct cloud response identifying the same gateway and confirming
the original grid-charging setting. It does not start charging or replay the
failed power request. Missing cloud permission fields, unavailable credentials,
unconfirmed resume, or changed gateway identity keep cleanup pending and leave
the previous control preference unchanged. A settings-restoration failure is
reported separately from an unconfirmed local resume. Update through HACS and
restart Home Assistant before retrying the Tariff selection.

From v2.12.1521, an omitted current cloud permission does not prevent a single
attempt to restore the saved **Grid Charging Off** setting for that verified
gateway. Omission is not confirmation: the setting must be explicitly reported
as restored before cleanup is cleared or the Tariff selection completes. An
explicitly malformed value still blocks recovery.

Manual Grid Charging changes and Tariff discharge preparation allow more time for Tesla's cloud setting to update. PowerSync polls the accepted request for 45 seconds, then resends it at most once if a fresh response still explicitly reports the opposite setting. The grid-setting step has a shared 60-second budget across configured sites; a later site receives only the remaining time. A missing setting does not trigger a resend.

Tariff discharge still requires confirmed Grid Charging Off for every configured site. PowerSync rechecks the current optimiser plan, telemetry, reserve, permissions and export restrictions before proceeding. Cancellation or failed confirmation retains the saved settings for restoration; another attempt cannot bypass unfinished restoration. A successful setting change is not proof of battery discharge. Update through HACS and restart Home Assistant to apply the change.

## Full battery and cached charging plans

From v2.12.1479, the optimiser checks fresh paired-gateway SOC before applying or extending a charge. At the configured charge ceiling, including 100%, it restores normal operation once and suppresses repeated cached charge attempts. It can resume charging when a later fresh reading is below the ceiling. Stale, failed or invalid local readings do not establish that the battery is full. The local command retains its independent safety check.

While import is free or negative, a full Powerwall is held instead so the grid supplies the home. Local V1R and Automatic use the 0 W hold, which needs No Idle turned off; otherwise the Powerwall returns to self-consumption. From v2.12.2060, a 0 W hold also runs on a site with no import limit anywhere: the gateway explicitly reports none and the optimiser's grid import limit is unset or 0. A 0 W hold adds no battery import, so a configured limit is still enforced against the home's own draw. A gateway configuration that cannot be read, or omits the import limit field, still refuses the hold. Tariff control keeps its charge command on. Automatic does the same while it is using Tariff after a failed or refused gateway command, because the 0 W hold cannot be sent then. From v2.12.2204, a 0 W hold also continues when solar exceeds home load without battery-export permission, because the battery exports nothing; an explicit gateway export limit still applies. From v2.12.2264, the hold also starts when the live price turns free or negative partway through a 5-minute interval and only the near-term plan has been updated. A refused full-battery hold is tried once more after a minute within the same 5-minute interval, for example when solar was still above the gateway export limit as the price turned negative. The reason for the refusal is logged as a warning. From v2.12.2275, the hold also starts as soon as the local reading reaches 100% during such a charge, instead of at the next 5-minute plan step.

When Preserve home battery is on during an EV charge, reaching the charge ceiling blocks battery discharge instead of returning to self-consumption. The backup-reserve hold cannot go above 80%, so above that Local V1R and Automatic hold the Powerwall at 0 W for the rest of the EV charge, renewed once per interval. Tariff control and batteries at or below 80% keep the reserve hold.

Optimiser charge logs label the requested watts explicitly. The local acknowledgement reports the accepted battery target separately; measured battery/grid power establishes the physical result. A 20 kW request followed by a 10 kW acknowledgement is not proof of 20 kW charging.

## Spread Import, Spread Export and EV charging

Home Assistant's Spread Import distributes battery charging across eligible same-price windows. Spread Export distributes planned export across eligible windows. They retain reserve, price, ownership and connection limits; Cloud does not expose these HA switches.

The optimiser already plans PowerSync-managed EV charging alongside the battery and treats supported native Tesla charge windows as fixed forecast demand without taking vehicle control. Spread Import now reserves the managed EV's planned power when redistributing battery energy, in addition to native Tesla demand already included in the load forecast. These sources are counted separately, once each.

From v2.12.1482, an optional native-window vehicle rate controller can share local battery headroom. Its default-off permission, supported windows and restoration rules are described in [Rate management inside Tesla charge windows](tesla-ev-charging.md#tesla-native-window-rate).

Every local battery lease uses fresh measured home load, including current EV consumption, to limit battery charging to available import headroom. Forecasts help plan future demand; they do not guarantee an unseen vehicle schedule or unreported load. Keep gateway site connection limits configured: software targets do not replace enforced electrical limits.

## Total grid import during Spread Import

From v2.12.1478, Spread Import levels total grid import across eligible windows while retaining planned battery watts for SOC and energy accounting. Paired LAN Powerwalls receive a separate grid-import target; each short lease uses fresh measured home/EV load and solar to calculate battery input. Missing forecast EV draw therefore leaves capacity available to the battery, and actual EV draw reduces battery input. Manual Charge input keeps its existing battery-power meaning. Other supported batteries receive their calculated battery targets; this does not establish the same local renewal cadence for every brand.

The command remains bounded by the configured charge rate, reported gateway charge ceiling and the tighter configured/gateway import limit. When home demand alone exceeds the target, the charging request falls to zero; it never silently becomes a discharge command. Loads that exceed a connection limit independently of battery charging cannot be fixed by a charge-only request. Keep gateway connection limits configured.

The optimiser uses reported charge/discharge ceilings and fresh gateway import limits without rewriting the saved battery rating. It replans from current SOC and remaining time, preserving its energy accounting after spreading. A capped command that cannot reach the grid target requests a throttled fresh solve. It cannot promise an energy target that the remaining time and available capacity make infeasible.

Battery Mode exposes `grid_import_target_w`, `power_target_basis`, `estimated_grid_import_w` and `grid_import_target_limited`. The estimate derives from the fresh pre-command load and acknowledged battery request; measured Grid Power remains the physical evidence. Optimisation status reports the planned grid target separately from planned battery watts and the acknowledged command.

## Tesla operating mode

Tesla defines `self_consumption` as Self-Powered and `autonomous` as Time-Based Control. The local timed-dispatch message contains battery watts and duration, or a resume request; it does not contain an operating-mode choice. PowerSync does not change the underlying Tesla mode to make a timed local command. Grid-charge permission, export rules, SOC protections and gateway power limits still apply. The legacy tariff path relies on autonomous/TOU behaviour, so its mode requirements must not be applied indiscriminately to native dispatch. Resume acknowledgement confirms the gateway accepted release; observe power and native mode readback to verify the resulting behaviour.

References: [Tesla energy operation endpoint](https://developer.tesla.com/docs/fleet-api/endpoints/energy), [aiopowerwall local protocol documentation](https://github.com/Teslemetry/aiopowerwall).


If the reply to a signed settings update is lost after submission, PowerSync retains the incident across restart. **Settings > System > Repairs** shows the affected site, attempted settings and incident ID. Ordinary settings pause until the request finishes or you explicitly resume through cloud.

From v2.12.2240, a gateway error that shows the update was refused does not create an incident. PowerSync falls back to Tesla's cloud for that change. Lost, empty, timeout, internal and other unclear replies still retain it. The log line `Powerwall settings update not confirmed by gateway` records the reply type and error code.

To resume, run **PowerSync: Resume Powerwall settings through cloud** (`power_sync.resume_powerwall_settings`) from **Developer tools > Actions** with the entry, site and incident IDs in the notice and `acknowledge: true`. This action does not change the Powerwall settings. Then use **Restore Normal** or make the intended settings change and supervise Tesla settings and measured Battery/Grid Power. Cloud confirmation and subsequent attempts remain available after restart or a failed cloud request. Local settings writes stay suspended and the original restore evidence remains with the incident; finishing active forcing does not settle that retained uncertainty.

This is supervised resumption, not proof that the old write finished. The local request contained a full configuration snapshot and may still apply after newer changes. Signature expiry, restart and matching readback do not prove completion. A genuine terminal reply updates only its incident and never replays an old setting or starts an old restore. Receipt observation cannot hold later authorised cloud requests or reload indefinitely. Dismissing the Repairs notice does not grant resumption.

The restriction covers local **settings** writes, including temporarily enabling or restoring grid-charging permission for a timed Local V1R charge. A retained incident for the same site keeps those changes suspended even after cloud access resumes. If an incident arrives while a temporary grid-charging change is owned, restoration stays pending rather than issuing another local settings write through the block.

Timed Local V1R battery-power commands are a separate actuator. A retained settings incident alone does not block a short power command, including the optimiser's 0 W battery hold, that requires no settings change and passes the normal identity, ownership, fresh-telemetry, SOC, power-limit and permission checks. Charging still requires grid charging already permitted. This does not settle the old request, clear its Repair, reopen settings writes, or establish that local control has been physically verified. Native Max remains subject to its separate settings-recovery admission checks.

**Restore Normal** finishes a current forcing override. After that owner has finished, the retained basis is a reference for supervised manual recovery; it is not replayed over newer settings. If the old write later changes settings, explicitly apply the intended settings through the normal cloud controls. An unrelated active override must still complete its confirmed cleanup before a new manual setting takes over; cloud recovery permission remains available if cleanup needs another attempt.

### Supervised adoption of current local settings

If an old generic settings request cannot be settled, an administrator can explicitly accept its remaining risk and adopt the current native configuration. This is a separate choice from cloud resumption: the earlier full configuration may still apply later and overwrite newer settings, including permissions and site limits. It is not proof that the old request finished.

In **Developer tools > Actions**, run **PowerSync: Recover Powerwall local settings under supervision** (`power_sync.recover_powerwall_local_settings`) with the affected `entry_id` and `operation: inspect`. The response supplies `site_id`, `incident_id`, and `recovery_revision`, plus the current import/export limits. Inspecting makes no settings change. If Repairs appears empty, check its ignored issues; ignoring a notice does not clear recovery.

Only after accepting that full-configuration risk, run the same action with `operation: resume`, the returned entry/site/incident IDs, `expected_recovery_revision` set to the returned revision, and both `acknowledge: true` and `accept_unknown_full_configuration_write: true`. Any change in the incident, pairing, ownership or configuration invalidates that inspection. Active controls (including an optimiser 0 W hold), submissions and unfinished restores must finish first; their records are retained on refusal.

Recovery makes two fresh native configuration reads, saves the accepted baseline and administrator acknowledgement alongside the original unknown incident, then resumes local settings and persistent site-limit access. The action sends no device command and does not replay saved settings. A new uncertain write blocks access again. The accepted exception survives restart only for its exact site and pairing. After re-pairing the gateway, the retained incident blocks again; run inspect and resume once more to accept it for the new pairing. If the result includes `remaining_incident_id`, repeat both steps for that incident. A storage-verification failure keeps runtime access blocked; restart or reload before inspecting a transition that reached storage but could not be verified.

The old outcome remains visible in the recovery inspection, control diagnostics and Repairs independently of whether the notice was ignored. A later genuine receipt updates only that historical incident. This recovery action applies to generic settings incidents; native site-limit transactions retain their own reconciliation path.

## Available grid-export targets

The Force Power export range respects both the configured site export limit and
the battery power available after current home load and solar. A gateway that
reports a 10 kW battery-output ceiling can provide about 2 kW of grid export
with 8 kW home load and no solar. A higher site export limit does not increase
the timed command's battery-output ceiling. The range refreshes with live data;
solar contribution can increase available export.

### Full-rate Max discharge

An explicit manual or automation **Max** discharge uses cloud tariff control when Tariff is selected. Its output is independent of the gateway’s learned timed-command ceiling. Numeric targets retain local wattage control and their live home/solar compensation. Max is not a promise to hold an exact grid-export target; installer site limits and reserves remain effective. When Automatic selects native tariff control, a stricter software export limit is temporarily applied and verified at the gateway. If that native takeover cannot be confirmed, it fails explicitly. The tariff, mode, reserve and export settings return through the existing restore lifecycle.


### Grid charging and fresh evidence

An optimiser charge using Local V1R may temporarily enable Tesla's grid-charging
setting only when PowerSync explicitly allows grid charging and current demand
and ownership checks permit it. The original disabled setting is saved before
the native write, verified before watts, and restored after acknowledged resume,
including on restart. Repeated requests retain the original baseline. Manual
requests do not inherit that temporary permission, and an external disable stops
renewal rather than triggering another enable.

Unknown write outcomes retain the signed command acceptance deadline and the
recovery obligation. A successful resume alone cannot clear a failed setting
restore; cleanup retries do not replay watts. Native config writes retain their
hash-checked merge, preserve unrelated fields, and reject conflicting edits.

Local snapshots retry an empty or incomplete DCQ once without combining values
from different attempts. Each returned sample carries its own acquisition start;
Automatic refreshes DCQ after slow config work and rechecks admission at the final
submission boundary. Missing or stale SOC still blocks control; the five-second
freshness limit and configured site limits remain in force.

A discharge renewal may also wait once when the sample has no SOC or grid
connection reading at all, because the accepted command still runs until its
lease ends. It sends nothing from that sample. A reading that shows low SOC or
an unhealthy or disconnected grid still releases. A discharge start reads the
gateway once more after an incomplete sample.

If a second consecutive missing or unreachable reading releases an optimiser
export, PowerSync re-plans 15 seconds later instead of waiting for the next
five-minute cycle. The release itself is unchanged. Any new export starts only
after fresh telemetry passes every normal check. A newer command cancels the
re-plan, and manual exports are not restarted.

If telemetry goes stale during a local renewal, PowerSync can read the gateway
once more before requesting power. This includes fixed-output renewals that age
out during final submission checks. The new read must pass all safety checks
within the original control window. If it cannot, PowerSync releases the lease.

If a discharge renewal's gateway reading still lacks battery, grid, home or
solar power after the client's retry, PowerSync sends no power request from
that reading. The accepted 30-second command keeps running, and PowerSync
reads again early enough to renew it with every normal check. This happens at
most once in a row. The reading must still show the grid connected and SOC
above the discharge floor, and it must pass the optimiser's SOC check and the
network export guard. Otherwise, and for charge or fixed battery output,
PowerSync releases the lease as before.

When the remaining dispatch window is too short for a new signed request,
PowerSync ends the renewal and releases the lease. The end of the window is
reported as a timeout.

The paired Powerwall Force Power slider has a stable range. The live charge
input and grid export limits are shown in its state attributes and still apply
during operation.

### Troubleshooting renewal timing

If support asks for renewal timing, open **Developer tools → Actions** in Home
Assistant and run this action in YAML mode after updating PowerSync and
restarting Home Assistant.

```yaml
action: logger.set_level
data:
  custom_components.power_sync.powerwall_local.dispatch_timing: debug
```

Keep using the battery normally. If a renewal fails, look in **Settings →
System → Logs** for the timestamped `Powerwall renewal timing` line from the
same event. The line shows how long the gateway reads and signing took,
observed Home Assistant event-loop delay, and the age of the sample at the
command checks. To stop the capture, run the same action with `warning` in
place of `debug`.

The `Powerwall local dispatch renewal stopped; releasing lease` error line
ends with the reason, for example `Missing or invalid battery power`. Logs
filtered to PowerSync lines therefore keep it even without the traceback.

For literal zero-power idle, charge/discharge to a percentage, persistent site limits and native backup windows, see [Advanced Powerwall controls](powerwall-advanced-controls.md).
