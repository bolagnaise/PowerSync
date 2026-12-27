# EV charging and shared chargers

- [EV charging actions in Home Assistant](#ev-charging-actions)
- [Price Level and Solar Surplus handover](#price-level-and-solar-surplus-handover)
- [Zaptec Price Level charging](#zaptec-price-level-charging)
- [EV SoC sensors with OCPP](#ev-soc-sensors-with-ocpp)
- [Charging cost per vehicle with OCPP RFID cards](#charging-cost-per-vehicle-with-ocpp-rfid-cards)
- [Multiple vehicles on one generic charger](#shared-charger-vehicles)

<a id="ev-charging-actions"></a>

## EV charging actions in Home Assistant

Use these PowerSync actions in Home Assistant automations or Developer Tools → Actions:

| Action | Setting controlled |
| --- | --- |
| `power_sync.set_solar_surplus_charging` | Solar Surplus enabled and thresholds |
| `power_sync.set_scheduled_charging` | Scheduled Charging enabled |
| `power_sync.set_price_level_charging` | Price Level enabled, recovery and opportunity thresholds |
| `power_sync.set_smart_schedule_charging` | Smart Schedule enabled for one configured vehicle |

Select your PowerSync integration and set **Enabled** to true or false. Smart Schedule also requires the exact configured vehicle ID. These actions set a desired state rather than toggling it, so retrying an automation does not reverse the setting. They preserve the other charging options shown in the PowerSync app.

The Solar Surplus and Price Level actions can also change that mode's thresholds. Include only what you want to change; **Enabled** is optional there, and anything left out keeps its saved value. Prices are in minor currency units per kWh, such as cents or pence. The same values appear in the PowerSync app and dashboard.

| Action | Optional settings |
| --- | --- |
| `power_sync.set_price_level_charging` | `recovery_soc`, `recovery_price_cents`, `opportunity_price_cents`, `home_battery_minimum`, `preserve_home_battery`, `no_grid_import` |
| `power_sync.set_solar_surplus_charging` | `household_buffer_kw`, `max_export_price_cents`, `home_battery_minimum`, `sustained_surplus_minutes`, `stop_delay_minutes`, `stop_on_battery_discharge` |

New setups use actions rather than adding EV mode switches to the integration screen. Existing Solar Surplus EV Charging switches retain their entity IDs and visibility, so current automations keep working, including device- or area-targeted switch actions. They are not automatically hidden or removed. You can migrate switch-based automations to `power_sync.set_solar_surplus_charging` at your convenience. Only hide an old entity after updating indirect automation targets too. Saved charging settings and the app's charging controls are preserved.

For example, an automation can disable Scheduled Charging when the home battery reaches your chosen minimum:

```yaml
action: power_sync.set_scheduled_charging
data:
  entry_id: YOUR_POWERSYNC_ENTRY_ID
  enabled: false
```

Re-enable it with the same action and `enabled: true`. Check battery charge both when your morning window begins and when it crosses the minimum; a numeric-state crossing alone misses a battery already below the threshold. Include an appropriate check after Home Assistant restarts. Use a margin above the battery's absolute minimum because telemetry and charging evaluation are periodic.

When a car starts charging by itself, Price Level doesn't stop it while Scheduled Charging allows charging at the current time and price. Scheduled takes over that charge. Price Level still stops it during a demand window that blocks grid charging, or when the car's external session policy is set to abort.

These actions change the mode's saved eligibility, not the physical charger directly. Scheduled Charging, Price Level and Smart Schedule apply changes on the normal EV evaluation cycle. Solar Surplus also uses its existing disable cleanup. Enabling a mode does not force a charging start, and disabling one mode does not disable other eligible charging modes. A successful action confirms the setting was saved, not that the charger physically stopped. Monitoring Mode and existing ownership and provider safeguards still apply.

## Solar Surplus charge limits

When Smart Schedule is enabled for a vehicle, standalone Solar Surplus stops at that vehicle’s Smart Schedule target. For a Tesla, the lower of that target and the charge limit reported by the car applies. With Smart Schedule off, Solar Surplus uses the Tesla charge limit. A vehicle at its ceiling is skipped so another eligible vehicle can use the surplus.

With two or more cars in Solar Surplus, only a car that can take power shares the surplus: not one reading No Power or Disconnected, and not one whose Tesla commands are held. A car left out that is still drawing keeps its draw reserved. With **Even**, when the surplus cannot give every car at least 6 A, it goes to cars in priority order instead of being split into trickles; the next car gets the remainder only when that meets its minimum. Splitting again needs about 10% more than the cars' combined minimums. A car dropped from the split keeps its draw reserved until it stops.

An automated Tesla stop is not sent when the car's own BLE bridge has just read it Stopped, Complete or Disconnected at 0 kW after PowerSync's last command; No Power still gets the stop, because charging can resume when the charger's power returns. When a car clamps a BLE charge-rate write (for example reports 5 A for a 1 A request), PowerSync counts the write as received and keeps the rate the car reports.

When Smart Schedule is on for a Tesla, its target and the car’s charge limit are linked. An edit in PowerSync updates the car, and a new limit reported by the car updates the schedule. When the link starts with different values, the lower one wins. Turning Smart Schedule off stops synchronization. An offline car can show a pending update until it reports again. Tesla accepts targets from 50% to 100%.

## Using EV charging with or without Smart Optimization

Scheduled Charging and Price Level can use the current retail rate from EPEX, Octopus or Localvolts with the battery optimizer switched off. A price-limited session waits when its provider has no valid rate covering the current time. Smart Schedule still needs live site power before increasing charging. Disabling Smart Schedule lets it clean up its own session if site telemetry goes offline.

When the battery optimizer includes Smart Schedule, it uses the vehicle's resolved charger limit and the price policy for its next departure. A five-minute cheap interval can supply five minutes of charging. A car plugged in between optimizer runs is not stopped by the earlier run's "unavailable" slot while it is charging. When solar charging ends, PowerSync doesn't wake a Tesla on Bluetooth that is already stopped and asleep. After you press Stop, Smart Schedule leaves the car alone for 15 minutes, whatever power source it planned; a start or Boost you press yourself still works straight away. Every PowerSync stop is logged with its reason, and Smart Schedule reports a solar session it is holding at 0 A as waiting, not charging. If two cars request **Preserve Home Battery**, ending one mode keeps the other car's protection active until its request also ends.

Tesla Wall Connectors that share power offer each plugged-in car only its split of the circuit while the cars sit idle, for example 16 A each on 32 A. With **Chargers share one circuit** on, Smart Schedule plans a car at the full circuit limit, less whatever the other cars have planned, and never leaves it less than an even split. Commands still follow the limit the charger offers at that moment, so a car speeds up as the others finish. If a car charges alone for 25 minutes and is still offered no more, Smart Schedule plans at that lower limit instead. A car that must reach its target by departure is planned to finish 25 minutes early when there is time, because the charger can take that long to raise a lone car to the full rate.

While you Boost one car, or run a timed charge, on a shared circuit, spare solar doesn't start another car on it. Waking a second car can halve the first one's speed. A car that is already charging carries on, and Smart Schedule can still start a car for its planned grid hours.

A car that must reach its target by departure uses spare solar first in sunny hours. If the plan would still fall short, Smart Schedule tops those hours up from the grid, even above your price limit. Demand windows still block grid charging.

## Smart Schedule grid price

In PowerSync Mobile, open **EV → Smart schedule**, select the vehicle and tap **Maximum grid price** under **Default Strategy**. The initial limit is 25 minor currency units per kWh, such as 25¢/kWh for an Australian site. Enter the most you want to pay for grid charging. The exact limit qualifies. Zero allows free or negative prices, and a negative limit requires the retailer to pay you at least that amount.

Tap a weekday to set a different limit or use the vehicle default. An overnight plan uses the weekday of the next departure in your Home Assistant time zone. With no departure, it uses the current local day. A saved price change applies at the next charging decision, including when an older plan is still displayed.

On the Home Assistant EV panel, find the car under **Smart Schedule**. Enter its **Maximum grid price** under **Default strategy**. Use **Weekday overrides** to set a different price for a day, or clear that day’s price to use the vehicle default. Choose **Save charging rules** for that car.

**Prefer Solar** can start on spare solar and can use eligible low-cost grid periods. **Cheapest** compares planned solar and grid costs. **Solar Only** can also use an eligible free-grid period. **Meet Deadline** can use grid power above the limit to meet a departure target. Vehicle readiness, battery protections and site import limits still apply.

## Site import limits during EV charging

From v2.12.1766, Dynamic EV reads Smart Optimization’s **Maximum grid import** on each charging control cycle. Changing or clearing that setting takes effect during the active session. When adjusting the rate, PowerSync rounds down to a whole amp if rounding up would exceed the site import limit. Independent site and charger limits still apply. With no configured site limit, battery-target charging uses a 12.5 kW fallback.

Tesla integrations such as Tessie, Tesla Fleet and Teslemetry accept a new charging current without confirming that the car applied it. While the car is charging, Dynamic EV now compares the rate it set with the car's own **Charge current** setting. If the car still reports a different current about two minutes after a change, PowerSync sends its rate again. If the car keeps ignoring it, PowerSync retries after 5 minutes and then less often, up to every 30 minutes. Manual fixed-rate charging is not affected.

With **Prioritise switch-only charging in Price Level** enabled, the charger starts only when its configured full draw fits both the measured site headroom and any current EV charging plan. PowerSync checks immediately before switching on, after any configured wake delay. Once the switch is on, it waits up to 150 seconds by default for fresh charging status or measured power. If you changed **Generic charger start confirmation timeout**, allow enough time for your charger to report. If the switch is already on and the charger or car already reads as charging, Price Level takes over from that reading (up to 60 minutes old) without waiting.

When Tesla command recovery holds a Scheduled start, PowerSync shows the vehicle as waiting and keeps control for the next eligible retry. Charging history begins once the car confirms charging. If the previous command has finished and the same vehicle and charging control are still available, PowerSync can set the permitted current before retrying Start.

After a Home Assistant restart, a sleeping Tesla reports no location until it wakes. If your Powerwall site's Wall Connector is currently connected and names that car's VIN, PowerSync counts the car as home. This needs a reading from the last 5 minutes and an exact VIN match. A location reported by the car itself always takes priority, and the result isn't remembered once the car unplugs.

A Tesla charging session that PowerSync still controls keeps adjusting the charging current and limit when its mode changes during the session, for example from Price Level to Solar Surplus. PowerSync continues only through the same vehicle and charging control that started the session, and only when no earlier command is still unresolved.

EV charging history records the car’s state of charge at the start and end of a managed session when that reading is available. For dynamic charging, intervals with insufficient evidence to attribute the power source still count toward total energy. Those intervals are excluded from estimated solar and grid energy and cost.

## EV SoC sensors with OCPP

In the integration's **EV Charging** options, set **EV battery SoC sensor** and, optionally, **Fallback EV battery SoC sensor** to percentage sensors for the same car. These existing fields also work with a single OCPP charger; leave **Enable generic charger** off when OCPP controls it. Previously saved sensor choices are reused.

PowerSync prefers a valid SoC reported by that OCPP connector, then tries your primary sensor and finally the fallback. The resolved value feeds the EV display, Smart Schedule and target-SoC checks. Invalid or unavailable readings remain unknown; Smart Schedule waits for a usable SoC and requests a stop if its charging session loses that reading.

The same two fields work with a Sigenergy charger, with **Enable generic charger** off. The EVAC is an AC charger and never reports the car's battery level, so PowerSync uses your sensors for **EV Battery Level**, the EV display and Smart Schedule. An EVDC's own reading takes priority; your sensors are used only when it reports none. If a Generic or OCPP charger is also enabled, the sensors may belong to that charger's car, so neither charger shares them.

The global sensor pair is not assigned automatically when multiple OCPP chargers or a separate generic charger are configured. Native per-connector SoC still works. For multiple cars sharing a generic charger, use the selected vehicle profiles below. See [EV SoC sources](ev-soc-sources.md) for source precedence and limitations.

## Geely cars (Geely Connect)

PowerSync reads Geely cars through the community [Geely Connect](https://github.com/YossiKon/geely-connect) integration, in the same way it reads BYD cars. Install Geely Connect from HACS first and sign in there. PowerSync never asks for or stores your Geely login. It then lists each Geely car under **EV Charging** with its battery level, plug and charging state, range and time to full. If you set **usable battery capacity** in Geely Connect, PowerSync uses it. Otherwise set a capacity override in the EV Charging dashboard.

Geely cars are telemetry only. Geely's cloud has no way to set the charging current or the charge limit, so your charger does the controlling. Use an OCPP, Zaptec, Sigenergy or generic charger, and pick the car's `sensor.<car>_battery` as the charger's **EV battery SoC sensor**, or add the car as a shared-charger vehicle. With a charger that can't be controlled, you can point **Enable generic charger**'s switch at the car's **Charging** switch for on/off control, but there is no amps control or solar following.

Some things to know:

- Geely allows one session per account, so Home Assistant and the Geely phone app sign each other out. That comes from Geely Connect, not PowerSync.
- A parked Geely stops reporting. PowerSync uses the car's own **Car Reported At** time, so an old battery reading shows as old.
- Pick a Geely Connect polling mode that updates often enough while charging (Normal or Live).

## Charging cost per vehicle with OCPP RFID cards

An OCPP charger measures the energy it delivers, but it doesn't report which car is plugged in. The only identifier it sends is the RFID card or app tag used to start the charge. When several cars share one charger, PowerSync uses that card to work out which car each charging session belongs to, so EV charging history can show energy and cost for each car.

PowerSync decides which car a session belongs to in this order:

1. **RFID card.** The card that started the session is assigned to a car.
2. **Selected EV.** You chose the connected car for this charger in the mobile app's shared-charger settings.
3. **Only vehicle.** Only one vehicle profile uses this charger.
4. **Unassigned.** Nothing identifies the car. The session still counts toward the charger's totals.

To set it up, give each driver their own card and start one charge with each. Recently used cards appear in the mobile app under **EVs & Chargers → RFID cards**, shown by their last four characters. Assign each card to its car there. In **Charging history**, choose a car to see its own sessions, energy and cost, or long-press a session to change which car it belongs to.

PowerSync only reads the card that started a session. It doesn't change which cards your charger accepts; manage that in the charger or the OCPP integration. Full card numbers are never stored or shown. Sessions started remotely by PowerSync or the OCPP integration carry no card, so they use the selected EV or the only vehicle instead. This requires chargers connected through the HACS OCPP integration.

## Price Level and Solar Surplus handover

When Price Level and Solar Surplus are both on, a charging Tesla keeps charging as control passes between them.

- **The price rises above your limit:** Solar Surplus takes over if spare solar covers the car's minimum current and the home battery is above the Solar Surplus minimum. It then follows the available solar. Otherwise Price Level stops the car.
- **The price falls back within your limit:** Price Level takes over and continues from the current charging rate, including when **Limit grid import** is on.

The car must report that it is charging, and no earlier Tesla command can be waiting for confirmation. If either check fails, control changes with the usual stop and start.

When Price Level does stop a Tesla because of the price, it waits until the price has stayed within your limit for 10 minutes before starting again. This keeps a price that moves around your limit from restarting the car repeatedly. Free or negative prices, and prices that stayed high for more than 30 minutes, start without this wait.

## Changing the Tesla BLE setup

After you change the EV provider, BLE prefix or vehicle mapping (for example from BLE only to Both with a VIN mapping), PowerSync releases the car's previous BLE command route on the next charging command. This happens only when the same bridge is still installed and no earlier command is unconfirmed. The next Start or Stop then uses the current setup, including a Scheduled Charging Stop for a car that started charging by itself outside the window. Before this, that Stop failed with `Could not find Tesla charge switch entity (switch.*charge)` and no Stop reached the car. If an earlier command is still unconfirmed, charging keeps waiting for transport recovery until that is resolved.

The same applies to a Fleet API or Teslemetry route after you change the Tesla control method (for example from Both back to Fleet API only). PowerSync releases the old route on the next Start, current change or Stop when the same vehicle entities are still installed, no earlier command is unconfirmed and no Boost or other timed session is still waiting for its Stop. If one is, switch the control method back until that session has stopped. Without this, Solar Surplus kept waiting for fresh charging-state confirmation and current changes were refused with `route_identity_changed`. Boost and a timed Start from the dashboard or app release the old route before they record their own timed session, so their own session no longer blocks the release; before this, they were refused with "Tesla finite EV producer binding changed before dispatch" or waited for Tesla command recovery and never woke the car.

Boost counts as started when the car's own report after the Boost Start shows it charging, even if PowerSync's charging session could not take over. PowerSync then owns the charge with the Boost end time, and a second Boost press is not refused by an earlier Boost whose start is now confirmed. While a PowerSync Start is running, charging that begins is treated as that Start, not as an external session ignoring the hand-over Stop before it. Start refusals name what claimed the car, and each Stop reason is logged once (again after 30 minutes if it repeats), not on every 30-second check.

## Learn from my trips: daily use

Smart Schedule's **Suggested from this car's trips** card shows how much battery the car uses on a typical day. Each trip's use is the battery level when the car left home minus the level when it came back. All trips that start on the same day are added together, so a commute plus errands counts as one day's use. A day is left out when any of its trips can't be measured (no return, missing battery reading, or charging while away), rather than being counted too low.

A sleeping car often reports no location overnight. A departure after that still counts. If the car charged overnight, the trip starts from the first battery reading after it left. Before this, each trip was treated as a separate day, and overnight departures were missed, so a car using about 20% a day could show 3.5%. The suggested target is still the higher daily use plus a 15% reserve, and never below the car's minimum (50% for Tesla).

Learning only raises the target. The target you set is the floor, so a week of short trips never lowers it. Before this, Learn could set a Tesla to 50% and a car sitting at 61% would skip charging overnight.

If you change the charge limit on a Tesla itself (Tesla app or the car's screen), PowerSync takes that limit as the Smart Schedule target, and Learn's daily update leaves the target alone until you next set it in PowerSync. Tesla target sync also keeps running after Home Assistant starts. Before this, it could stop a few seconds after each start, so a limit changed on the car was ignored, and a target changed in PowerSync was not sent to the car, until the next restart.

## Tesla Fleet and Teslemetry for the same car

When a car is exposed by both the Tesla Fleet integration and the Teslemetry integration, PowerSync sends its cloud commands and wake-ups through Tesla Fleet, which does not use Teslemetry command credits. Teslemetry is used for that car only when its Fleet controls are unavailable. Telemetry such as charging state and cable status is still read from whichever integration reports it more reliably. A paired Tesla BLE bridge stays first when it is available.

If Teslemetry reports that the account is out of command credits, PowerSync records the refused command as not sent (Teslemetry checks credits before it contacts the car) and stops using Teslemetry for a cooldown. Tesla Fleet commands for the same car continue normally. Before this, one Teslemetry credit refusal also paused Fleet commands, and the refused command was held as an unconfirmed command until recovery.

## Zaptec Price Level charging

With Price Level enabled and **PowerSync controls charging** selected, PowerSync applies your price limit even when charging begins after authentication in Zaptec. **Allow hands-off external charging** leaves that session under external control until a fresh charger reading confirms it was unplugged. Manual and Boost ownership remain separate.

An accepted current setting or resume request leaves the session waiting until a charger poll detects power or phase current. A Zaptec session can report charging while the car is still drawing 0 W. PowerSync keeps the Price Level home-battery protection while its command is unresolved. Invalid readings do not confirm a stop. A completed session releases its battery protection without repeatedly restarting the car at cheap prices.

The same pending-command handling applies when Zaptec uses an associated Tesla vehicle for its charging decision. Ambiguous vehicle associations cannot independently start the same charger. Unchanged current allocations can be reused only after a fresh installation readback confirms them; requests for a different allocation still respect Zaptec's update interval.

PowerSync applies current limits to the installation linked to the selected charger in Zaptec. If current control is refused after updating, reconnect Zaptec in PowerSync's Home Assistant integration options to refresh the charger and installation pairing.

A force-discharge timer, or a force charge you started yourself, pauses automatic EV evaluations. The optimiser's own grid charging does not, so Price Level can start the car in the same cheap period. Quick EV Charge is a manual session and does not inherit Price Level's **Preserve Home Battery** setting.

<a id="shared-charger-vehicles"></a>

## Multiple vehicles on one generic charger

The EV Charging dashboard can store multiple vehicle profiles for the configured generic charger. Each profile has its own SOC entity, usable battery capacity and Smart Schedule settings, including target SOC and weekly departure times. The charger retains one meter, one controller and one charging-session identity.

In **EV Charging → Shared charger vehicles**, add each car with its SOC sensor and usable battery capacity. Before swapping cars, stop charging, unplug the car and wait for a fresh disconnected charger reading. Choose **Connected vehicle** before plugging the next car in. Expand Smart Schedule to set the selected car's target and departure times. These settings are restored when that car is selected again.

Selection is manual. The charger meter and connection-status entities must describe the physical charger, not one particular vehicle. PowerSync does not infer which car is connected from SOC values. Missing selection or unavailable selected-car SOC blocks Smart Schedule charging. The physical meter still contributes once to the EV/Home load split.

A vehicle cannot be switched or removed while charging, a command is pending, or charger recovery still owns the loadpoint. Stop/recovery records are preserved. Deleting an inactive profile does not remove another car's saved schedule. Existing single-car configurations retain their existing behavior until the first shared-charger profile is created.
