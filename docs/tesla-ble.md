# Tesla BLE setup and telemetry

- [Tesla BLE charging-power freshness](#tesla-ble-power-freshness)
- [Tesla BLE charging freshness and confirmation](#tesla-ble-reliability)
- [Update your Tesla BLE bridge](#update-your-tesla-ble-bridge)
- [Install a new bridge from your browser](#install-a-new-bridge-from-your-browser)
- [Use the ha-tesla-ble integration instead of an ESPHome bridge](#ha-tesla-ble)
- [Native Tesla Charge on Solar over BLE](tesla-ev-charging.md#tesla-native-solar-ble) (optional Pedro package `esphome/charge-on-solar.yaml`)

## Update your Tesla BLE bridge

Every Tesla BLE bridge has a **charging-amps maximum** fixed when its firmware is built (`charging_amps_max`). Home Assistant refuses any charging current above it, so Boost, Solar Surplus, Smart Schedule and Price-Level can never charge faster over Bluetooth than that number, even when the car and charger allow more. Many bridges were built with 15 or 16 A.

PowerSync shows a Repairs notice (**Settings > System > Repairs**) when a bridge:

- runs PedroKTFC-family firmware that doesn't report the car's charging limit (anything older than the PowerSync bridge firmware v2.12.1870), or
- reports a car limit higher than the bridge's own maximum.

These steps are for the PedroKTFC firmware family (see [Choose the firmware family](#choose-the-firmware-family)). A yoziru-family bridge keeps its own component and the [Yoziru recovery adapter](#yoziru-recovery-adapter); don't switch it to the Pedro packages below. To lift its cap, raise the charging-amps maximum in its own YAML and install it wirelessly. PowerSync doesn't show the update notice for yoziru bridges, because that family doesn't publish the car-limit sensor.

**What to do (Pedro family):** rebuild the bridge with the PowerSync bridge firmware from v2.12.1870 and `charging_amps_max: "48"`. The car still applies its own limit (for example 32 A on a 7 kW Wall Connector, or 15 A on a 15 A circuit), and the bridge now reports that limit as `sensor.<prefix>_charge_current_request_max` so PowerSync uses it.

If you built the bridge yourself in ESPHome, open its YAML in your ESPHome dashboard and:

1. Set `charging_amps_max: "48"` under `substitutions:`.
2. Point the PowerSync references at `v2.12.1870` or newer: `tesla_ble_component: github://bolagnaise/PowerSync@v2.12.1870` and the `powersync_stop_recovery` package `ref`. The full block is in [Install the companion component](ev-command-recovery.md#install-the-companion-component).
3. Keep the device name, VIN, BLE MAC address, Wi-Fi, API and OTA keys exactly as they are, then select **Install > Wirelessly**.

The car's pairing key is stored on the bridge and survives a wireless update, so you don't re-pair. Entity IDs stay the same. If Home Assistant adds an area prefix to the new sensors (for example `sensor.garage_<prefix>_charge_current_request_max`), rename them back to `sensor.<prefix>_...` under **Settings > Entities**, because PowerSync looks them up by those names.

If you no longer have the bridge's YAML or its OTA password, the wireless update is refused. Flash it over USB with the [PowerSync Tesla BLE installer](https://bolagnaise.github.io/PowerSync/ble/) instead (Chrome or Edge on a computer), then pair the car again.

### Install a new bridge from your browser

The [PowerSync Tesla BLE installer](https://bolagnaise.github.io/PowerSync/ble/) flashes a ready-made Pedro-family bridge with the PowerSync companion and a 48 A maximum onto an ESP32, ESP32-S3, ESP32-C5 or ESP32-C6. You don't need ESPHome, YAML or passwords:

1. Plug the board in over USB, select **Install Tesla BLE bridge** and enter your Wi-Fi when asked.
2. Add the discovered **Tesla BLE** device in Home Assistant (**Settings > Devices & services**).
3. PowerSync fills in the bridge's **Tesla VIN** from your Tesla integration within about 15 minutes, or you type it in yourself. The bridge then finds the car over Bluetooth.
4. In the car with your key card, press **Pair BLE key** on the device and accept the key on the car's screen.

The device is named after its address (for example `tesla_ble_dd95d4`). PowerSync finds one bridge by itself; with several, enter each prefix in PowerSync's Tesla BLE settings.

<a id="ha-tesla-ble"></a>

## Use the ha-tesla-ble integration instead of an ESPHome bridge

[yoziru/ha-tesla-ble](https://github.com/yoziru/ha-tesla-ble) talks to the car through Home Assistant's own Bluetooth adapter or Bluetooth proxies, so you don't need a dedicated ESPHome Tesla BLE bridge. It is a separate project from the ESPHome firmware, although both appear as "Tesla BLE".

1. Install **Tesla BLE** from yoziru/ha-tesla-ble in HACS, add your car and pair its key. PowerSync was built against version 1.1.14.
2. Pair a key that may control charging. **Vehicle controls** also lets it wake the car.
3. In PowerSync, open **Configure > EV Charging** and set the Tesla control method:
   - **Tesla BLE (ha-tesla-ble integration)** uses only this integration. There is no cloud fallback.
   - **Both** tries an ESPHome bridge first if you have one, then ha-tesla-ble, then Teslemetry Bluetooth, then your cloud vehicle integration. If a Stop cannot be confirmed over Bluetooth, the next Stop uses your cloud vehicle integration. When the car has no cloud charge switch, it goes to the bridge again.

PowerSync finds the car by its VIN. There is no entity prefix or VIN mapping to enter, and you can rename the entities.

PowerSync uses it to read battery level, charging state, plug state, power and charge limit, and to start, stop, set amps, set the charge limit and wake the car.

What to expect:

- **Home and away.** The car counts as home while it is in Bluetooth range. Out of range is treated as unknown, not away, because a sleeping car or a weak signal looks the same. Leave the integration's tracker enabled; PowerSync needs it for this.
- **Lost answers.** PowerSync waits for the car's own answer to each command. If the answer is lost it checks the car's next report, and holds further starts and amp changes until the car's state is known. Stop is always allowed.
- **Sleeping car.** Smart Schedule and other starts wake the car first. PowerSync doesn't wake it only to sync the charge limit.
- **Update times.** Home Assistant shows these entities as updated on every Bluetooth message. PowerSync uses the time the car last sent each report instead.

<a id="tesla-ble-power-freshness"></a>

## Tesla BLE charging-power freshness

### Vehicle presence and plug status

The ESPHome node's Wi-Fi connection does not establish that the vehicle is
connected over BLE. When both node Status and BLE Status exist, PowerSync requires
both to be on before using BLE readings as current plug or home evidence. Older
bridges exposing only one of these entities remain supported.

On a PowerSync installer-image bridge, the **BLE Status** entity watches a
placeholder address and always reads off, because the bridge learns the car's
address at runtime. PowerSync reads the bridge's connection to the car from its
**BLE disconnected time** sensor instead (0 while connected) and turns that
sensor on automatically if it is still disabled by the firmware's default. A
sensor you disabled yourself is left alone.

The multi-car firmware (esphome-tesla-ble-multi) has neither entity per car, but
publishes a **Present** sensor for each one (`binary_sensor.<prefix>_present`).
PowerSync uses it to find the car and to tell whether it is nearby. When Present
is off, the car's last plug and charging readings are treated as out of date.
Present stays on for several minutes after the connection drops, so PowerSync
never treats it as proof of a live connection. Do not rename it to
`_ble_status`: PowerSync would then take it for a live connection.

A bridge exposing none of these entities gets no vehicle entry of its own, because
PowerSync cannot tell whether its readings are current. If a Tesla Wall
Connector reports the plugged-in car's VIN and your Tesla BLE vehicle mapping
maps that VIN to the bridge, PowerSync shows the bridge's battery level on the
Wall Connector entry, so EV Battery Level and the dashboard are not left at
`--%`. A connector that reports no VIN, or an unmapped VIN, still shows no
battery level.

With **Tesla BLE** as the only EV provider, PowerSync controls a car by its
bridge. Settings saved under the car's VIN still apply: PowerSync uses your
Tesla BLE vehicle mapping, or matches them itself when there is one bridge and
one saved VIN. If settings exist under both names, the bridge's are used.

An unavailable native cable sensor and an expired idle charging-state report do
not establish that the car is plugged in. If native connectivity is also unknown,
an expired home location is no longer presented as confirmed home presence.
PowerSync shows unavailable status until new evidence arrives; connection loss
does not prove that the vehicle is away. Fresh idle reports and known cable-on
readings remain usable, including for sleeping vehicles.

When an explicitly paired bridge reports a newer BLE disconnect, expired Fleet
home, cable-on and Charging reports no longer establish current connection.
Fresh repeated reports still count even when their values have not changed.
The vehicle becomes unconfirmed rather than being declared away; possible stale
charging power stays unknown in EV/Home accounting. Expired Wall Connector
reports cannot restore that connection. A fresh connector report identifying
the exact vehicle can restore it.

### Vehicle telemetry freshness

The EV card tracks communication with the car separately from its charging-power
measurement. Fresh BLE charging-state or battery-level reports count as current
telemetry even when their values have not changed and Fleet data is older. A
fresh state-of-charge report can update the car's telemetry status while its
charging power remains unavailable. Pair each bridge with the correct vehicle
in multi-car installations; one bridge cannot refresh another car.

PowerSync uses matching raw receipt timestamps when a bridge provides them,
otherwise the individual HA entity's report time. An expired or invalid receipt
cannot be replaced by the time HA republished that field. These display times
do not renew charging power, prove a plug-state change, or confirm a command.
Without receipt entities, PowerSync retains the legacy HA timestamp behavior;
it cannot distinguish a replayed cached value from a new native sample. This
release does not add receipt support to the bridge's firmware.

BLE connectivity alone is not fresh vehicle telemetry. A bridge may reconnect
while retaining old SOC, charging state and power readings. The legacy bridge
`Last update` text also lacks a timezone and can describe non-charging data, so
PowerSync does not use it to renew these readings. If that timestamp stops
advancing, check the bridge's vehicle-data polling as well as its connection.

### Charging-power readings

PowerSync accepts the optional raw charging receipt timestamps supplied by a
Tesla BLE bridge. This keeps confirmed steady power usable when Home Assistant
suppresses repeated equal numeric readings. The maximum measurement age remains
90 seconds.

For PedroKTFC bridges, enable the upstream
[charging freshness package](https://github.com/PedroKTFC/esphome-tesla-ble/blob/main/docs/charging-freshness.md)
in each bridge configuration, then rebuild and install its firmware. The bridge
must publish `sensor.<prefix>_charge_power_received` alongside
`sensor.<prefix>_charge_power`. Bridges using the `charger_power` alias must expose
its matching `charger_power_received` entity instead. Each configured vehicle
prefix has its own readings and receipt timestamps.

PowerSync uses the receipt entity's timestamp **state value**, not its HA update
time. A reconnect replay therefore cannot renew an old measurement. Missing or
invalid native measurements must not renew the receipt. Malformed, unavailable,
future, or timezone-free receipt timestamps are rejected; a fresh timestamp alone
cannot supply missing numeric power. The receipt only measures power freshness:
explicit stopped/completed states and command confirmations keep their existing
checks, including post-command vehicle readback.

If the matching receipt entity does not exist, PowerSync retains the existing
HA `last_reported`/`last_updated` behavior. Updating PowerSync alone cannot make
an older bridge provide raw receipt timestamps. HA `force_update` or a timer
which republishes cached data is not a replacement for a raw measurement receipt.
Use the unmodified native power sensor: custom filters that delay or suppress
valid values can separate the numeric reading from its raw receipt timestamp.

To verify, observe a steady charging session for more than 90 seconds: the
numeric power may stay unchanged, but the receipt timestamp must advance on
native samples and PowerSync EV/Home readings must remain available. When raw
power reports stop, the receipt must stop advancing and the old power must
expire. Test each bridge separately in a multi-vehicle installation.

<a id="tesla-ble-reliability"></a>

## Tesla BLE charging freshness and confirmation

PowerSync needs real vehicle samples even when charging power stays constant.
Home Assistant can suppress equal ESPHome measurements, so an ordinary HA
`last_updated` timestamp cannot provide that guarantee. The optional packages
below publish native receipt timestamps and paired raw values on every valid
sample. No timer, requested current or calculated power renews them.

PowerSync still expires power after 90 seconds without fresh data. With a
`<sensor>_sample` entity, it also requires the raw value and displayed value to
agree before accepting that sample's timestamp. This handles either delivery
order between the two HA entities. Invalid samples, clocks and mismatched
filters produce unavailable evidence rather than a fabricated fresh reading.
Existing timestamp-only packages and older HA-timestamp installations remain
compatible; their capability is reported separately.

PowerSync refuses a BLE Start before dispatch when fresh vehicle telemetry
reports `Complete`. This avoids an unnecessary recovery hold when the bridge
declines to restart a vehicle already at its charge limit. Stale completion
readings still require the normal fresh-data check. This prevention does not
clear existing retained commands; use the supported recovery action for those.

When the car itself refuses a BLE Start, PowerSync records the attempt as
refused rather than unconfirmed, so no recovery hold is created. The car
refuses Start with `requested`, for example, when it is already asking for
charge but the charger supplies no power. The EV status then shows
`car refused Start: requested`. Automatic control waits 15 minutes before
asking that car again, on any route; a Start you press yourself is sent at
once. This needs the PowerSync companion firmware with the
`sensor.<prefix>_powersync_command_result` entity on the same ESPHome device
as the Charger switch (see [Install the companion
component](ev-command-recovery.md#install-the-companion-component)). The bridge
now stops retrying any vehicle action the car refused with a reason, and logs
the reason as a warning. Without that entity a refused Start stays
unconfirmed, as before.

A car that stays awake and stopped never produces a new charging-state or
Asleep update, because Home Assistant suppresses equal values. After a Wake,
PowerSync therefore also accepts a paired `<sensor>_sample` power packet stamped
after the Wake, alongside a known charging state, as proof that the vehicle
responded before it sends Start. A Stop sent to a car already reporting a
stopped state confirms when a paired packet from after the command shows less
than 50 W and both the power sensor and its `_sample` entity were bound to the
same bridge before the command. A timestamp-only `_received` receipt or an HA
`last_reported` time does not qualify for either check.

### Choose the firmware family

Preserve the existing device name, entity IDs, VIN, BLE address, board,
credentials, keys and pairing. Build from each bridge's own YAML. Do not flash a
sample configuration or a test binary: build fixtures use dummy identities.
Updating HACS alone cannot add the ESPHome entities below.

#### PedroKTFC

Keep the existing `base.yml`, `common.yml`, `project.yml`, and `client.yml`
packages pinned to PedroKTFC commit
`651b4c25dcb24ce8d16d625a51868576e83bf2fe`. Add this package after them:

```yaml
packages:
  powersync_charging_freshness:
    url: https://github.com/bolagnaise/PowerSync/
    ref: v2.12.1681
    files:
      - esphome/charging-freshness-pedro.yaml
```

This family uses component keys `charge_state`, `charge_power` and
`charging_state`. It also publishes a paired Current limit sample directly from the native current-setting field, even when the value is unchanged. It adds Charge level, Charge power and Charging state
`received` and `sample` entities. Keep their default entity names aligned with
the corresponding measurement names.

The PowerSync [Stop recovery companion](ev-command-recovery.md#tesla-ble-stop-recovery) now includes
this package automatically. Use either the standalone freshness package or the
companion's inclusion. Replace a separate upstream `charging-freshness.yml`
include rather than stacking duplicate callbacks. Freshness does not grant
recovery by itself; the general command-history action also needs the complete producer reset and readback transaction.

#### yoziru

Use [yoziru/esphome-tesla-ble v2026.10.6](https://github.com/yoziru/esphome-tesla-ble/releases/tag/v2026.10.6)
or later, the first release with native power receipts. Set every yoziru package
and component source to that release; a `bolagnaise/esphome-tesla-ble` pin is no
longer needed for freshness. Its packages select TeslaBLE v6.7.0. Keep that
family's package/API configuration; it is incompatible with the Pedro recovery
component.

Include PowerSync's package after yoziru's `common.yml` and `client.yml`. Do not
also include yoziru's own `charging-freshness.yml`, which defines the same IDs:

```yaml
packages:
  powersync_charging_freshness:
    url: https://github.com/bolagnaise/PowerSync/
    ref: v2.12.1681
    files:
      - esphome/charging-freshness-yoziru.yaml
```

This family uses `charger_power`, preserves `tesla_charger_power_sensor`, and
adds Charger Power Received and Charger Power Sample. It opts into repeated
native power reports; estimated power is excluded. Freshness alone does not add recovery. The optional yoziru recovery adapter
below supplies its own producer hold and correlated native samples.

The Pedro package was compile checked for ESP32 and ESP32-S3 with ESPHome
2026.10.2. The yoziru package builds for ESP32 in the recovery adapter's upstream checks
with ESPHome 2026.11.1. Compilation is not installation or hardware verification.

### Command confirmation

After one charging write, PowerSync allows up to 35 seconds from service
handover for fresh readback. This covers the Pedro queue's existing 30-second
command ceiling plus a readback allowance; it is a finite observation window,
not a guarantee that every vehicle responds within it. A pre-write health
probe retains its separate 10-second budget.

The wait can press the exact same-device Force Data Update button at most
three times. It never repeats Start, Rate, Limit or Stop. It checks the original
owner, request deadline, producer metadata and entity bindings throughout.
A Stop, expired request or changed identity ends the wait. Start still needs
fresh Charging state plus actual current or native power; a switch echo alone
cannot confirm it. A timeout remains an uncertain outcome and preserves the
journal and safety hold.

#### Unchanged current settings on Pedro bridges

The v2.12.1681 Pedro freshness/stop-recovery package supplies `sensor.<prefix>_current_limit_sample`. PowerSync can use its paired value and timestamp to confirm a current setting even when HA suppresses an identical update to the Charging amps number. The sample and Current limit sensor must retain their default entity IDs and belong to the same ESPHome device as Charging amps. Missing, stale, mismatched or rebound samples cannot confirm a command. This does not use actual charging power to infer a requested current setting.

Update PowerSync through HACS and rebuild the existing Pedro bridge YAML using the v2.12.1681 package references. Preserve its identity, keys and pairing; do not install a build fixture. Updating HA alone does not add the sample. This addition does not apply to yoziru firmware.

#### Automatic release of unconfirmed commands

From v2.12.1864, PowerSync doesn't send a current setting the car already reports. If the car-reported Current limit and the Charging amps number already equal the target, and the bridge's Last update sensor changed within the last 2 minutes, PowerSync counts the setting as applied and sends nothing. Without a companion sample, HA suppresses the unchanged value, so a repeated write could never be confirmed.

From v2.12.1870 the same rule applies when a request is above the bridge's Charging amps maximum. Home Assistant rejects the request before it reaches the car, and PowerSync falls back to that maximum. If the car already reports the maximum, PowerSync counts it as applied and sends nothing, instead of re-writing an unchanged value that leaves an unconfirmed command blocking the next start.

The Charging amps maximum is set in the bridge firmware, not by the car. If it is lower than the maximum current configured in PowerSync, every BLE charging mode is limited to it, and PowerSync logs a warning once per restart. To charge at the full current, set the bridge's `charging_amps_max` substitution to `"48"` in its ESPHome YAML and reinstall the firmware, using the PowerSync companion from v2.12.1870 so the car's own limit is published (see [Install the companion component](ev-command-recovery.md#install-the-companion-component)).

An unconfirmed command no longer holds the car indefinitely on its own:

- **Current setting:** retired within about a minute, without a cloud read. Whether it landed or not, the car charges at its previous or new current, and the next setting replaces it.
- **Start or Stop:** after a 3-minute settle window, the first fresh charge-state report from the Tesla cloud retires it, whatever charging state it shows. Control then resumes from that state. PowerSync reads the cloud at most every 5 minutes while waiting, never wakes the car, and never requests a paid refresh.

A bridge quarantine, non-BLE uncertainty or an incident that covers another vehicle still needs the supported whole-inventory recovery action below.

Some multi-car bridges publish a value only when it changes, and have a
`Present` sensor for each car but no connection or receipt sensors. On these, a
car that stays stopped never sends a newer charging state. PowerSync releases an
unconfirmed Start or Stop at least three minutes after it was sent, once the
bridge shows the car stopped with no draw, or charging, and a later value such as
battery, range or energy added arrives with the same car's charging data. A
stopped car falling asleep also counts. Values that all return
together when the bridge reconnects do not count.

For the same bridges, Wake and Start accept a car that is in range, already
awake, plugged in and stopped, although nothing new is published. Wake then takes
about 80 seconds, because the cars share the bridge's Bluetooth link. The Start is
still confirmed only when the car reports charging.

### Inspect a hold without commands

Call `power_sync.get_ble_recovery_status` with response data enabled and, when
needed, the exact PowerSync `entry_id`. It reports:

- Each configured bridge's receipt capability and current power freshness.
- The retained attempt/hazard operations from the authoritative history union.
- Which whole-inventory recovery action applies to Stop-only or mixed charging history.
- Whether the configured bridges expose the companion recovery protocol.
- `binding_blockers`: why recovery would answer `non_stop_or_unproven_history`,
  for each held record and as a summary. See [Find what blocks
  recovery](ev-command-recovery.md#ble-recovery-blockers).

This action reads existing HA data only. It does not refresh telemetry, restart
bridges, change settings, clear journals or unlock control.

During a recovery hold, the Energy flow card can still show charging power when
the connected bridge provides fresh, matching native charging and power samples.
PowerSync uses that measured draw to separate EV and household load. The recovery
hold still blocks new charging commands and requires the normal recovery procedure.

### Recovering uncertain charging commands

The companion firmware's protocol-2 whole-inventory transaction can now reconcile
Start, Stop, current and charge-limit history through
`power_sync.recover_ble_command_history`. The existing Stop-only action remains
available. See the [complete recovery procedure](ev-command-recovery.md#tesla-ble-stop-recovery).

Recovery freezes writers, drains actual HA submissions, restarts the original
bridges into persistent read-only mode, obtains advancing native stopped/zero
reports from every declared vehicle, and saves the exact release before firmware
unlock. It preserves original unknown outcomes and never replays an old Start.
A failed read, changed identity, interrupted Stop or save failure retains the hold.

This is operational state reconciliation, not an OEM assertion that no historical
vehicle command can ever produce a delayed effect. It follows the stateful
command recovery model also used for native providers. Normal setting admission,
current regulation and command confirmation remain in force. Freshness firmware
alone does not implement this transaction; the Pedro companion is not compatible
with the yoziru family. Use the corresponding adapter below; an integration
update alone cannot add firmware recovery capability.

#### Yoziru recovery adapter

Install this only when PowerSync is holding an uncertain charging command that
you need to recover. **The bridge blocks charging commands from its first boot
with this adapter** until that recovery completes, and again if its storage is
erased. The same applies if you update a bridge from the previously documented
revision `1a807b0` and never ran a recovery on it. Use a PowerSync release that
includes [PR281](https://github.com/bolagnaise/PowerSync/pull/281); earlier releases
cannot release a bridge that has no held command. Pair the bridge before adding the adapter.

Preserve the existing board, VIN, BLE address, device name, entity IDs and keys.
Set your yoziru packages to v2026.10.6, then replace the component source and
library with these revisions:

```yaml
external_components:
  - source:
      type: git
      url: https://github.com/bolagnaise/esphome-tesla-ble
      ref: ad15b203fe20aec5309272e19b453e2aaa90cfc3
    components: [tesla_ble_vehicle, tesla_ble_listener]

esp32:
  framework:
    components:
      - name: tesla-ble
        source: https://github.com/yoziru/tesla-ble.git
        ref: v6.7.0

packages:
  powersync_recovery: !include /config/esphome/stop-recovery-yoziru.yaml
```

Use `esphome/stop-recovery-yoziru.yaml` from the same PowerSync source as this
guide. It includes the paired freshness package; remove a separate freshness
include to avoid duplicate IDs. Keep the existing `tesla_ble_vehicle_id` used by
the client package. The companion creates the same HA proof/request entity names
and uses the same complete-inventory action as Pedro.

The component refuses recovery builds with an incompatible TeslaBLE library.
Recovery accepts only the car's authenticated answer to a request the bridge
just sent; unsolicited, replayed and unencrypted reports cannot renew it.
The original producers are frozen before reboot, the read-only hold survives
reboots, and firmware commit failure remains held. Recovery reads can wake the
car, so they stop after five minutes if recovery does not complete; the hold
stays until you run recovery again. Library support is released in
[TeslaBLE PR126](https://github.com/yoziru/tesla-ble/pull/126); the adapter is
under review upstream in [component PR306](https://github.com/yoziru/esphome-tesla-ble/pull/306).

ESP32 builds with ESPHome 2026.11.1 pass. Recovery against a physical vehicle and
power loss during recovery have not been tested. The source/build fixtures
use dummy identities and must not be uploaded to a real bridge. Build each
bridge from its own preserved configuration. No firmware upload or live recovery
is implied by those checks.
