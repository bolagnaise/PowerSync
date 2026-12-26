# EV command and headroom recovery

- [Recovering held charging commands on a BLE-only Tesla bridge](#tesla-ble-stop-recovery)
- [Recover native Tesla charging after a lost response](#tesla-native-recovery)
- [Recover retained EV charging headroom](#ev-headroom-recovery)
- [Reset a lost Tesla EV recovery store](#ev-recovery-store-reset)


PowerSync leaves the Tesla bridge's Bluetooth connection under your control.
An uncertain charge command can pause further charging commands while the
bridge stays available for vehicle readings. A supported recovery checks the
original vehicle and bridge, then requires fresh proof before charging can
resume. If Bluetooth was previously switched off, check the recovery status
before enabling it. A bridge can still have an unresolved command in its history.

<a id="tesla-ble-stop-recovery"></a>

## Recovering held charging commands on a BLE-only Tesla bridge

PowerSync can reconcile retained **Start, Stop, current and charge-limit** history without Tesla Fleet or
Teslemetry when every affected ESPHome bridge runs the companion recovery
component below. This is an operator-triggered recovery; updating PowerSync
alone does not clear a held command.
It does not establish why an earlier Stop went unconfirmed or guarantee that
the original communication failure will not recur.

A charge-limit write is confirmed, and an earlier unconfirmed one clears on its
own, once a bridge reply after the write shows the requested limit, even when
the value did not change.

PowerSync checks supported stock ESPHome bridge holds automatically when the
same vehicle has a fresh stopped reading with zero current and zero power.
It restarts only the matched bridge and checks new readings from the linked
Tesla provider. The background check leaves a sleeping car asleep and uses
no paid data refresh. The companion procedure below requires the complete
affected vehicle and bridge history.

If Boost encounters an existing Bluetooth hold, it tries recovery before
making any charging or charge-limit request. Tap **Boost** again when PowerSync
says recovery is finished.

This route covers exact original bridge/device/entity bindings and an explicitly
confirmed complete vehicle inventory. It refuses unknown operations, conflicting identity, omitted vehicles and changed pairing.
The compatibility action `recover_ble_stop_history` remains restricted to Stops;
use `recover_ble_command_history` for an inventory containing positive commands. A legacy
bridge alias remains a journal alias; the VIN you supply is a declaration of the
physical vehicle, not reconstructed historical evidence.

Do not use this procedure if a bridge was moved between vehicles during the held
history, any affected vehicle/producer is missing, or the historical inventory is
uncertain. Do not delete recovery files, re-pair keys, change VIN mappings or
manually toggle the recovery request entity. Preserve a backup of the current
HA recovery files, bridge YAML and working firmware before updating.
Another held recovery incident in the same PowerSync entry also requires
support review before this whole-entry recovery can proceed.

### Install the companion component

Keep EV automations and other writers paused while installing and recovering.
The vehicle must be available to BLE and already report stopped, complete,
disconnected or no-power, with actual current and power both zero. Recovery
reads vehicle state; it does not stop an actively charging vehicle for you.
A PowerSync Stop request interrupts recovery and retains its existing native
provider path where configured. The companion bridge remains protected until
recovery completes; an interrupted run cannot unlock from earlier samples.

The v2.12.1673 companion also handles an unknown sleep status immediately after
the recovery reboot. It uses the bounded wake path until an actual awake status
is available, instead of repeatedly reading a sleeping vehicle without waking it.
Update both PowerSync references below and rebuild the companion for this fix;
an HA-only update cannot change the installed bridge firmware.

The v2.12.1647 companion fixed recovery queries being deferred while a vehicle
is asleep. An explicit recovery can use the existing authenticated wake path
to obtain fresh readings; ordinary background polling still lets sleeping cars
sleep. Existing v2.12.1641 companion installations must update both PowerSync
references below and rebuild each original bridge for this fix. Updating only
the HA integration does not change bridge firmware or release a hold.

1. Update PowerSync through HACS and restart HA.
2. In **each affected bridge's existing YAML**, preserve its device name, VIN,
   BLE address, credentials, board settings and keys. Pin the four PedroKTFC
   packages and add the recovery package as shown below. Replace the existing
   package block rather than importing a second copy of those four packages.
3. Compile and install using ESPHome. If ESPHome 2026.11.0 reports that
   `format_hex` is undeclared, update both PowerSync references below to
   `v2.12.1776` and rebuild. Retain the existing pairing. Do not press Pair or
   Regenerate key.
4. Wait for HA's ESPHome connection to return. Verify both new entities belong
   to the same ESPHome device as its Charger switch:
   `sensor.<prefix>_powersync_recovery_proof` and
   `text.<prefix>_powersync_recovery_request`. If HA assigned different entity
   IDs, restore these names before recovery. Do not change the existing Charger
   identity or create replacement entities to bypass a refusal.

Merge these substitutions with your existing ones:

```yaml
substitutions:
  tesla_ble_component: github://bolagnaise/PowerSync@v2.12.1870
  BLE_library: https://github.com/PedroKTFC/tesla-ble.git#969f05f9dfdd5bfb9f3da5ad6b9f5c2265be133b
  # Highest current Home Assistant may request. The car applies the charger's
  # real limit, which PowerSync reads from Charge current request max.
  charging_amps_max: "48"

packages:
  tesla_packages:
    url: https://github.com/PedroKTFC/esphome-tesla-ble/
    ref: 651b4c25dcb24ce8d16d625a51868576e83bf2fe
    files:
      - packages/base.yml
      - packages/common.yml
      - packages/project.yml
      - packages/client.yml
  powersync_stop_recovery:
    url: https://github.com/bolagnaise/PowerSync/
    ref: v2.12.1870
    files:
      - esphome/stop-recovery.yaml
```

The companion now also publishes `sensor.<prefix>_powersync_command_result`
when the car refuses a vehicle action with a reason. The bridge stops retrying
that action instead of timing out five times, and PowerSync records a refused
Start as refused, so it creates no held command (see [Command
confirmation](tesla-ble.md#tesla-ble-reliability)). Point both PowerSync
references at a release containing this change to get it; keep the entity's
default name.

From v2.12.1870 the companion publishes `sensor.<prefix>_charge_current_request_max`, the highest current the car accepts from the connected charger (the Tesla app's charging-current maximum). PowerSync uses it as the BLE charger limit. Set `charging_amps_max` to `"48"` as shown: it only bounds what Home Assistant may request, and a lower value caps every BLE charging mode. A bridge built with 15 A, for example, never charges above 15 A on a 32 A charger.

The v2.12.1652 recovery package also includes native charging receipt and paired-value entities automatically; do not add a second freshness package. See [BLE reliability](tesla-ble.md#tesla-ble-reliability) for firmware-family compatibility, the matching yoziru recovery adapter, and the operational recovery policy.

The companion component is separately licensed under AGPL-3.0; see
[its source and notice](../esphome/NOTICE.md). Existing upstream binaries do not
provide this protocol. The pinned packages preserve the upstream controls; the
recovery lock temporarily rejects vehicle mutations, including pairing/key
changes, while it collects proof.

### Confirm the entire affected inventory

In HA **Developer tools → Actions**, run `power_sync.recover_ble_command_history`
using YAML mode. Replace the example prefixes and VINs with your actual values.
The prefix is the existing entity prefix, without `switch.` or `_charger`.
Include **every affected bridge and vehicle** in this entry in one call.

```yaml
action: power_sync.recover_ble_command_history
data:
  entry_id: YOUR_POWERSYNC_ENTRY_ID
  confirm_complete_history: true
  inventory:
    - prefix: tesla_flinn
      vin: YOUR_FIRST_17_CHARACTER_VIN
    - prefix: tesla_yf88
      vin: YOUR_SECOND_17_CHARACTER_VIN
```

Each configured bridge is a separate car, so you can also recover one bridge on
its own: another configured bridge's held history stays held, and that car's
commands neither wait for nor interrupt this recovery. A record from a bridge
prefix that is no longer configured still has to be included.

Only set `confirm_complete_history: true` when you can confirm those same
physical vehicles account for the entire held history. One bridge used for
multiple historical vehicles is unsupported. Do not guess or omit a vehicle to
make recovery pass. With multiple PowerSync entries, supply the affected entry
ID explicitly.

The action can take several minutes. PowerSync first holds new commands and
waits for outstanding HA submissions. Each bridge saves a unique request and
restarts into a persistent read-only session. It accepts only fresh vehicle
responses matching new queries, and requires repeated explicit stopped state,
zero actual current and zero power. A BLE presence signal, Wi-Fi uptime, old HA
state or a timer cannot substitute for these responses.

All declared bridges must pass before **any** covered record is retired.
PowerSync saves the proof and release before unlocking the bridges. The original
unknown command outcomes remain unknown in history. Recovery does not replay a
saved Start or claim that an earlier Stop succeeded. Normal automation can issue
new commands after successful recovery; resume paused automations deliberately.

### Release a held bridge with no uncertain command

Companion firmware can start held when PowerSync has no uncertain command, for
example on its first boot or after its storage is erased. `get_ble_recovery_status`
then shows `bridge_held: true` and `bridge_held_without_history`. Run the same
action with that bridge and vehicle. PowerSync restarts each held bridge, waits
for repeated fresh stopped, zero-current and zero-power reports from the car, and
then releases it. Bridges that are not held are left alone.

### If recovery is interrupted or refused

Leave the records, pairing and bindings intact. The action returns
`success: false` with a reason when required proof or scope is missing. A refusal
is not permission to clear a journal or manually enable the BLE switch.

<a id="ble-recovery-blockers"></a>

#### Find what blocks recovery

If recovery answers `non_stop_or_unproven_history`, run
`power_sync.get_ble_recovery_status` and read `binding_blockers`. It compares
each held command with the bridge as it is now. It changes nothing.

| Value | Meaning |
| --- | --- |
| `esphome_entry_changed` | The bridge was removed and added again in ESPHome, for example after a re-flash. If only Stops are held, see [Clear held Stops after re-flashing the bridge](#reflashed-bridge-stops). |
| `device_changed`, `entity_unique_id_changed`, `entity_platform_changed` | The saved control now belongs to a different device or firmware identity. |
| `entity_renamed` | The saved control has a new entity ID. Restore its original name. |
| `entity_missing_or_disabled`, `charger_entity_missing_or_disabled` | The saved control or the bridge's Charger switch is missing or disabled. |
| `pairing_settings_changed` | The EV provider, BLE prefix or vehicle mapping changed after the command. |
| `quarantine_bridge_changed`, `vehicle_changed`, `saved_route_changed` | The record belongs to a different bridge, vehicle or route. |
| `attempt_record_missing`, `unsupported_operation`, `not_a_bridge_command` | Bridge recovery cannot cover this record. |

When `saved_ev_provider` appears, the EV provider setting is the only pairing
setting that changed. Select that provider again, run recovery, then change it
back if you need to. An empty list means the saved bindings match; recovery
still checks the complete inventory and fresh readings from the car.

If all records were durably released but a bridge unlock was interrupted, repeat
the **same complete inventory**. PowerSync checks the completed incident and
collects fresh proof before finishing that exact generation's unlock. It does
not create a new incident or restart a completed bridge. A further bridge reboot,
identity/configuration change or new retained command can require support review.

If HA stopped before release, the incident remains held. Repeating the same
inventory creates a fresh bridge recovery generation and obtains new proof;
previous samples cannot release it. If the vehicle is charging, native fields
are unavailable, or the bridge cannot provide the required proof, recovery stays
held. Keep the returned reason and the recovery records for support.

If another uncertain Stop was recorded during an interrupted attempt, repeating
the same complete inventory includes that additional Stop after checking its
original bridge and vehicle binding. This also covers an original quarantine
preserved under a history key when a later Stop reused its previous key.
PowerSync preserves the earlier scope and
requires fresh proof from every bridge before retiring any record. Missing old
records, changed bindings and unsupported command operations still require support review.

Rollback: keep held bridges and EV automations contained and contact support
before restoring older firmware. A downgrade removes the companion firmware's
persistent read-only enforcement; it is not a recovery method. No customer
firmware installation, charging command or live recovery is performed by the
release itself.

### Operational recovery policy

The general action uses protocol 2 to retire executable bridge work through a
persistent read-only lock and verified reboot, then checks new source-native
stopped/zero reports for every declared vehicle. It records operational
reconciliation while retaining each historical outcome as unknown. It does not
claim a later Stop cancelled an earlier command, or that the vehicle provides a
public queue-drain guarantee. Subsequent controls use normal ownership, current
limits, site headroom and confirmation.

The existing companion firmware already supplies the needed producer reset and
read-only acquisition transaction; no pairing change or protocol upgrade is
required. Firmware without this protocol must use its separately supported stock
recovery route or install the compatible companion. Pedro and yoziru packages
are different firmware families. Use the [yoziru adapter and matching library
pins](tesla-ble.md#tesla-ble-reliability) for that family; do not
flash the Pedro component onto yoziru.

<a id="reflashed-bridge-stops"></a>

### Clear held Stops after re-flashing the bridge

Installing the bridge firmware from the web installer erases the board,
including its encryption key, and Home Assistant adds it as a new ESPHome entry.
Stops held from before the re-flash then refuse normal recovery with
`non_stop_or_unproven_history`. Use this procedure when
`power_sync.get_ble_recovery_status` shows
`candidate_step: recover_reflashed`. You don't need a backup.

1. Pair the bridge with the car again, and check that the bridge's **Tesla VIN**
   is set. Keep charging automations paused.
2. Make sure the car is not charging.
3. As the Home Assistant owner, open **Developer tools → Actions** and run:

   ```yaml
   action: power_sync.recover_readded_ble_stop
   data:
     step: recover_reflashed
     confirm_complete_history: true
     inventory:
       - prefix: tesla_ble
         vin: YOUR_17_CHARACTER_VIN
   ```

   Replace the prefix and VIN with your own. Only confirm the history if this
   bridge has controlled no other car since the first held Stop.

PowerSync matches the board by its hardware (MAC) address, reads that address
again from the live bridge, then restarts the bridge and waits for fresh
stopped, zero-current and zero-power readings from the car. It clears every
held Stop on that bridge together. A changed bridge prefix or car mapping
setting does not block it. The old Stops keep their unknown outcome in history.

It covers Stops only. A held Start, current or charge-limit command, a different
board, or an old ESPHome entry that still exists keeps everything held. If it
fails partway, run the same action again.

| Error | Meaning |
| --- | --- |
| `original_bridge_registry_mismatch` | The held Stops belong to a different board or a renamed Charger switch, or the old ESPHome entry still exists. |
| `bridge_was_not_replaced` | The bridge has the same ESPHome entry as the held Stops. Use **Recover held BLE Stops**. |
| `non_stop_or_unproven_history` | A command other than Stop is held, or a saved record does not match this bridge. |
| `authenticated_bridge_mismatch` | The live bridge reported a different hardware address. |
| `fresh_stopped_vehicle_proof_unavailable` | The bridge did not get fresh readings showing the car stopped. Wake the car nearby and run it again. |

### Recover one held Stop after re-adding its ESPHome bridge

Use this procedure if Home Assistant assigned a new ESPHome entry ID to the
same bridge and the original charger, device and vehicle still match the saved
Stop. It requires the PowerSync companion firmware, one known vehicle and an
unchanged encryption key used only by that bridge. Keep charging automations
paused while you recover.

1. On your computer, keep a Home Assistant backup from before the bridge was
   re-added. Use the decrypted download from **Settings → System → Backups**
   with Home Assistant settings included. You do not need to restore it.
2. As the Home Assistant owner, open **Developer tools → Actions**, select
   **PowerSync: Recover a Stop on a re-added ESPHome bridge**, and choose
   **prepare**. Enter one inventory item with the original bridge prefix and
   the vehicle VIN. Confirm the inventory only if it covers the entire held
   history. Copy the returned challenge.
3. Download the [local backup script](../scripts/tesla_ble_continuity_proof.py)
   and run it on your computer with Python 3.9 or later. Use the path to your
   downloaded backup and the challenge from step 2.

   ```shell
   python3 tesla_ble_continuity_proof.py /path/to/backup.tar 'YOUR_CHALLENGE'
   ```

4. Run the same Home Assistant action with **recover**, the same inventory and
   the script's response within 20 minutes of preparing the challenge. Keep
   the backup and encryption key private.

PowerSync authenticates the live bridge with the verified key before it
restarts the bridge and checks fresh stopped, zero-current and zero-power
readings. If the archive or live bridge fails verification, the hold remains
in place. A successful run preserves the original Stop's unknown outcome and
does not release any separate headroom reservation.

If you need to retry before release, prepare a fresh challenge. If the
read-only status already reports `bridge_commit_pending`, repeat
**Recover held BLE Stops** with the same inventory to finish unlocking the
already released bridge.

<a id="tesla-native-recovery"></a>

## Recover native Tesla charging after a lost response

A Fleet, Teslemetry or Tessie timeout can occur before or after a command executes.
PowerSync keeps the original attempt as `sent_unknown`. It now separates that
historical uncertainty from the operational decision to resume charging control.

### Automatic recovery

PowerSync checks retained native Tesla command holds automatically, including
after a Home Assistant restart when no charging session remains active. These
background checks use existing Tesla Fleet, Teslemetry or Tessie telemetry:
they do not refresh the provider, wake the car or send charging commands. The
checks back off when reports are missing or stale, and advancing vehicle data
can bring the next check forward. The inspection action below shows the last
automatic result and next attempt.

Passive recovery needs complete, advancing reports close enough to satisfy the
90-second freshness limit. A provider that updates less frequently, a sleeping
or offline car, missing fields or conflicting readings keeps the hold in place.
An eligible active charging request can still use the existing bounded provider
refresh described below; passive checks never enable extra cloud polling.

Solar Surplus also retries its existing recovery path when an uncertain Start
left a nonzero possible current but vehicle telemetry is unavailable. Possible
load remains reserved for electrical safety; it does not count as measured
solar surplus. Recovery must complete and the current charging plan must still
permit charging before normal control can resume.

When a completed session's old ownership lease is the only route mismatch,
a new PowerSync-owned charging request can carry the same verified native
producer into its new lease automatically. Unresolved commands, finite cleanup,
changed providers/entities and other owners remain protected. Inspection reports
producer-binding and session-scope matches separately so a real connection change
is distinguishable from a completed session's old lease.

If that lease ended and no controller owns the car any more (for example a
Home Assistant restart cleared ownership before a confirmed Stop), PowerSync
releases the old native route instead of refusing every later command with
`route_identity_changed`. It does this only when the producer binding is
unchanged and nothing is unresolved: no unknown attempt, hazard, cleanup fence
or pending Boost or finite obligation. No command is sent; the next request
selects its route normally. Another owner keeps the route protected.

Changing the Tesla control method, BLE prefix or vehicle mapping also changes
the saved route's pairing, so neither rule above applies. A Start, current
change or Stop releases that native route when the pairing really changed, the
exact command entity and the session's Start entity are unchanged, and the same
unresolved-history checks pass. This applies whoever owns the session, because
the old pairing can never be carried into a new lease. A Stop releases only a
lease-scoped native route; an unscoped native route already admits the same
producer's Stop. A Stop also releases a settled BLE route after a pairing change
under the same checks, so it can reach the car's current bridge instead of
falling back to a native lookup.
A Boost or other finite session still waiting for its Stop keeps the route
protected, and that Stop still needs the original control method.
A new Boost or finite Start runs the same releases before it journals its
own cleanup obligation, because that obligation would otherwise fence the
release the Start needs. Any earlier obligation still fences it.

A new charging request can reconcile old native Start, Stop, current or limit
attempts when:

- the journal is loaded and valid, and the original producer identities still match;
- no provider submission is running and configuration, ownership and generation remain unchanged;
- the uncertain commands have settled for at least 60 seconds (120 seconds for Teslemetry, whose command retry window can last 90 seconds);
- two advancing vehicle charge-state reports, separated by at least three seconds, show stopped/complete/disconnected/no-power, zero current and zero power, with valid unchanged requested current and charge limit.

This also works with an older current request whose numerical value was never
saved. It does not reconstruct that value or claim the earlier command succeeded.
Instead, it records the exact attempt IDs and current vehicle observations, saves
the operational recovery, and advances the control generation. Normal command
admission then checks ownership, electrical headroom and the requested settings.

If the car is charging, use the normal **Stop** control before requesting Start.
A charging or contradictory observation keeps recovery pending. A failed recovery
attempt backs off for 60 seconds, persisted across restart; it does not create a
permanent per-session retry latch. Intentional Stop pre-emption permits an
immediate new recovery request. Missing historical submission timing gets one
finite, durable settling interval without backfilling the old record. Stop remains available and interrupts an in-progress reconciliation.

Recovery performs a bounded provider refresh, using the exact independent cloud
reader when the ordinary coordinator retains a stale document. Teslemetry may
require a paid refresh. Tessie recovery uses its source-state GET with caching
disabled. Reconciliation never invokes a wake or charging command by itself. Offline/asleep vehicles can recover after fresh reports become available.

Where an obsolete managed reservation exists, recovery also obtains fresh local
meter samples and feeds the two observations through the existing allocator.
Only the captured car's reservation can settle; other vehicles keep their demand.
Unavailable electrical evidence retains the reservation and normal admission
continues to enforce it.

The original records and unknown outcomes survive restart. Recovery does not
manufacture terminal proofs or delete history. A new uncertain command gets a new
hold and requires new observations.

This is state reconciliation under [Tesla's documented stateful-command timeout
model](https://developer.tesla.com/docs/fleet-api/getting-started/best-practices).
The settling period and repeated observations are operational safeguards, not a
vendor guarantee that no delayed historical command can ever execute. Ordinary
setting confirmation, current regulation and electrical admission remain active.

### Read-only inspection

In **Developer Tools → Actions → PowerSync: Inspect Tesla EV recovery status**:

```yaml
action: power_sync.get_ev_recovery_status
data:
  entry_id: YOUR_POWERSYNC_ENTRY_ID
  vin: YOUR_UPPERCASE_17_CHARACTER_VIN
```

Specify the PowerSync entry when multiple entries are loaded. The response covers
only that VIN. It distinguishes missing/malformed history, producer changes and
native uncertainty, and identifies the fresh reports needed for reconciliation.
The inspection action itself does not refresh, wake, send controls or change history.

BLE history uses the companion firmware recovery described in
[Tesla BLE recovery](ev-command-recovery.md#tesla-ble-stop-recovery). Reconciliation never adopts another
provider, vehicle, disabled entity or changed pairing to escape a retained hold.

<a id="ev-headroom-recovery"></a>

## Recover retained EV charging headroom

An uncertain Tesla charging command can leave a conservative EV reservation
that blocks Powerwall battery grid charging. Previously, automatic recovery
could only wait for the provider's cached charge data to advance. A fresh log
does not make that data advance.

After updating through HACS and restarting Home Assistant, use **Developer Tools
→ Actions → PowerSync: Recover EV charging headroom** for the affected vehicle.
Enable **Allow provider refresh** to authorize this attempt. Teslemetry refreshes
can consume credits. For multiple PowerSync entries, specify the PowerSync
configuration entry ID.

```yaml
action: power_sync.recover_ev_headroom
data:
  vin: YOUR_17_CHARACTER_VIN
  allow_provider_refresh: true
```

The action requests up to two independent native vehicle charge reports and two
local Powerwall meter updates, with a five-second interval so normal two-second
meter polling can satisfy the unchanged three-second acquisition-progress check. Each round
has an eight-second read timeout. There is a one-minute cooldown per vehicle
after an attempted recovery. There are no automatic paid retries or background
changes. The car must be able to provide fresh data; the action does not wake it.

A successful response includes `success: true` and `reservation_cleared: true`.
This means the targeted reservation has been removed durably after verified
readback. It does not start battery charging: retry the intended charge action
or allow the optimizer's next cycle. Other battery or EV safety checks still
apply. Success does not establish historical command execution or actual battery
grid charging.

If an unconfirmed native Start, Stop, rate or limit command still holds the
vehicle (status reason `native_recovery`), the action first runs the same
read-only native reconciliation a later charging command would. It makes two
live reads of the car's charge report and requires both to show it stopped. Automatic
recovery reuses only the telemetry the car has already sent. Tesla Fleet polls a
vehicle about every ten minutes, so that path may never see two fresh stopped
reports. On success the uncertain command is retired with its historical outcome
still unknown, and the reservation is settled in the same call. Otherwise the
action returns `native_recovery_unconfirmed` with the stored reconciliation
result and the preflight status. Nothing is commanded and the car is not woken,
so an asleep car must be woken in the Tesla app before you retry.

If a Scheduled Charging session has ended, its expired ownership lease no longer
blocks read-only recovery for the same verified native vehicle source. Unresolved
commands, changed identities and active owners still block recovery. This applies
to existing retained reservations after updating; no store edit is needed.

**PowerSync: Inspect Tesla EV recovery status** now includes `headroom_recovery`.
It reports the command route and read-only settlement route separately, whether
a sidecar hold exists, whether a matching reservation is loaded, and the exact
native-source selection verdict and matching-source count. It does not refresh
the vehicle or meter. `no_retained_history` describes the command journal; it does
not mean no headroom reservation exists. A `native_source_unavailable` response
also includes this projection under `preflight`; send that response if refused.

### Timing the automatic release in logs

After a PowerSync Stop, the reservation releases on its own once two fresh,
aligned vehicle and local Powerwall readings show the car stopped and no
charging owner holds the loadpoint. With a VIN-mapped Tesla BLE bridge (EV
provider **Tesla BLE** or **Both**) that publishes the
[charging freshness](tesla-ble.md#tesla-ble-power-freshness) receipts, two
fresh bridge receipts after the Stop showing the car Stopped, Complete or
Disconnected at 0 A also release it. The two receipts can be up to 15 minutes
apart, because a bridge polls an idle car slowly. That proof needs no new Teslemetry or Fleet
API report and no Powerwall reading aligned with it, and logs `fresh Tesla BLE
readings confirm the car stopped` (or `is unplugged`). Until then, cloud tariff
force charge
refusals log `Cloud tariff force charge refused to protect shared EV headroom:`
followed by the check that refused it. The release itself logs
`EV headroom reservation released for ...XXXX` at info level, where `XXXX` is the
last four VIN characters. With `custom_components.power_sync: debug`, each
retained cycle also logs `EV headroom reservation kept for ...XXXX:` with the
reason, such as reading ages or PowerSync's unconfirmed Stop. Scheduled
Charging reports that Stop as `awaiting vehicle confirmation of PowerSync's Stop`
instead of an external owner.

If the action returns `success: false`, keep the reservation and use the returned
`error` to choose the next step:

| Error | Meaning / next step |
|---|---|
| `provider_refresh_confirmation_required` | Enable Allow provider refresh for this attempt. |
| `reservation_not_found` | This VIN has no retained managed reservation; another guard may be blocking charging. |
| `reservation_scope_mismatch` | Check the VIN and PowerSync entry ID. |
| `native_provider_required` / `native_source_unavailable` | A uniquely identified, enabled Tesla Fleet or Teslemetry native source is required. BLE-only evidence cannot use this action. |
| `local_meter_unavailable` | The configured local Powerwall meter cannot be refreshed. |
| `site_busy` / `recovery_cooldown` | Let the current operation finish; wait one minute before another recovery attempt. |
| `recovery_scope_blocked` / `recovery_scope_changed` / `reservation_identity_changed` | Ownership, an unresolved recovery hold, or source/configuration changes prevent settlement. Resolve that cause; do not reset the store. |
| `fresh_readback_unavailable` | The provider/meter failed, timed out, or did not supply a usable fresh charge report. No wake is attempted. `round` (1 or 2) and `failed_check` (`vehicle_read`, `vehicle_read_error`, `vehicle_report_rejected`, `meter_refresh_timeout`, `meter_refresh_error` or `meter_update_failed`) show which check refused. A `vehicle_read` failure includes a non-identifying `vehicle_read.reason`, such as `timeout`, `provider_error` (with `error_type`), `older_than_read_start` or `not_newer_than_cutoff`, plus the `stage` (`refresh` or `read`) and, where available, the rounded `sample_age_seconds`. |
| `vehicle_not_stopped` | The charge report does not establish a stopped vehicle with zero current and power. `round` and `vehicle_report` (the reported `charge_state`, `charger_actual_current`, `charger_power` and rounded `sample_age_seconds`) show which value refused. |
| `settlement_not_confirmed` | The readings did not meet the existing timing/alignment and consistency checks. |
| `recovery_failed` | Recovery could not finish, including a possible persistence failure; retain the error response for support. |

No additional diagnostic log is required to try this action. If it cannot finish,
send the response and attempt time first; request further logs only for a specific
unanswered failure.


<a id="ev-recovery-store-reset"></a>

## Reset a lost Tesla EV recovery store

PowerSync keeps its record of uncertain Tesla commands in a recovery store. If
that store is missing (for example after restoring a partial backup) or cannot
be read, PowerSync holds every new Tesla charging command, and the hold returns
after each restart. **PowerSync: Inspect Tesla EV recovery status** shows
`headroom_recovery.sidecar_hold` as `sidecar_missing` or `sidecar_malformed`.

Because the lost record can no longer show which commands were uncertain, check
each Tesla on this PowerSync entry first: it should be stopped, or charging in a
way you expect. Then run:

```yaml
action: power_sync.reset_ev_recovery_store
data:
  confirm_vehicles_checked: true
```

The action only runs for those two reasons. Other holds, such as a store that
failed to load or save, can clear after a restart and are refused. An unreadable
store is copied to `power_sync.ev_transport_recovery.<entry_id>.reset_backup`
before it is replaced. The new store records when it was reset and why. The
action sends no vehicle command.

| Response | Meaning |
|---|---|
| `success: true` | A fresh store is in use and the hold has cleared. `backup_saved` says whether an unreadable store was kept. |
| `confirmation_required` | Set `confirm_vehicles_checked: true` after checking each Tesla. |
| `no_resettable_hold` | No missing or unreadable store is holding commands; `hold` shows any other reason. |
| `backup_failed` / `save_failed` / `reload_failed` | Nothing was discarded without a backup; the hold remains. Send the response for support. |
