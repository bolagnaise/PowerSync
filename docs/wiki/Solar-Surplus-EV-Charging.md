# Solar Surplus EV Charging

Use **Solar Surplus EV Charging** on the PowerSync **EV Charging** device to
control the same setting as the app's Solar Surplus toggle. Its suggested entity
ID is `switch.power_sync_solar_surplus_ev_charging`; Home Assistant may assign a
suffix if that ID is already in use. The switch supports `switch.turn_on`,
`switch.turn_off`, and `switch.toggle` in dashboards, scripts, and automations.

Turning it on enables automatic Solar Surplus evaluation using your existing
vehicle, surplus, battery SOC, and export-price settings. Charging starts when
those conditions are met. Turning it off saves the disabled setting and
immediately requests a stop for Solar Surplus sessions; other charging modes
keep their own controls. A failed charger stop is logged, so an off switch is
not confirmation that the physical charger stopped.

Solar Surplus also pauses while the current export value is above your
Solar Surplus export limit, because exporting is then worth more than charging
the car. The vehicle status names the export value and the limit. When there is
no solar generation, such as at night, the status says "No solar generation
right now" instead. The limit only applies to solar charging; planned grid
charging and manual charging are not affected.

When spare solar drops below the car's minimum, Solar Surplus lowers the car to
that minimum and stops it once **Stop after surplus ends for** has passed. The
home battery can feed the car during that wait. From v2.12.2223, turn on **Stop
straight away if home battery is discharging** to skip the wait whenever a
reading shows the home battery discharging. It is off by default and only
applies to a Tesla when **Tesla BLE (ESPHome)** is PowerSync's only connection
to the car. It is ignored if PowerSync also has a cloud connection to the car, because
the extra stops and starts would use up cloud command credits. It doesn't
change Smart Schedule. The car starts again after your usual start delay, so
expect more stopping and starting on cloudy days.

For a Tesla Wall Connector with a local Home Assistant entry, PowerSync can
match the connector's serial number to the vehicle reported by Tesla Fleet or
Teslemetry. A fresh unplugged reading prevents a Solar Surplus start while
older Tesla telemetry still shows the car connected. The matching connector's
recent unplug can still be used if Tesla clears the charger’s vehicle identity
first and PowerSync observed the plug session. A newer vehicle cable-on report
lets PowerSync evaluate the next charge session.

When the car reports stopped, an open contactor and fresh readings from the
same Wall Connector let PowerSync distinguish standby draw from charging.
For a Tesla waiting to start, draw below one amp is treated as standby when
there is no charging indication or unresolved Start. Solar Surplus can start
the car when the configured conditions are met.

If you tap **Boost** while Solar Surplus is waiting, fresh stopped readings
allow PowerSync to hand over control without sending a Stop first. A handoff
that fails before Start shows the reason and clears the temporary Boost
record. A command awaiting vehicle confirmation stays in transport recovery.

While Solar Surplus is waiting for the home battery to reach its minimum, it
can request a stop if the Tesla starts charging on plug-in. This requires
PowerSync control of that vehicle and fresh, matching charging state and power.
The hands-off external charging setting continues to leave those sessions alone.

If the home battery level is unavailable, PowerSync does not treat it as an
empty battery. A car that is already charging keeps following the surplus, and
the battery minimum and pause thresholds wait until the level returns. A car
that has not started yet, or is paused for the battery, waits with the reason
"Waiting for the home battery level". Smart Schedule follows the same rule.

A short gap in the car's battery level or a price does not end a charge that
is already running. Solar Surplus, Smart Schedule, Price Level and Scheduled
keep the current charge for up to 15 minutes and log "continuing for up to
N min while it returns". If the value is still missing after 15 minutes, they
stop or pause as before. A car that is not charging yet still waits for the
value before starting.

A "not plugged in" reading from an offline bridge or unavailable entity, or an
unavailable location tracker, does not end a charge PowerSync is running while
the car itself reports charging. A real away location, such as `not_home`,
still ends it, and these readings still hold a car that has not started.

When Solar Surplus ends a session for a Tesla it never started (for example,
when you turn it off, the charge limit is reached, or Smart Schedule or Boost
takes over), it skips the Stop only if the car is proven already stopped.
With a Tesla BLE bridge, that proof is a fresh 0 kW report from the car's own
bridge, with Stopped reported since the bridge connected. A stock ESPHome
bridge must report Stopped and 0 kW together, and 0 A if it has a current
sensor. With Fleet or Teslemetry, PowerSync also requires that the vehicle
telemetry shows nothing newer. Otherwise a Stop is sent. This avoids a Stop
the bridge cannot confirm, which would otherwise be held as an unresolved
command.

On sites that limit export to zero, Solar Surplus can briefly lift the export
limit to see whether the car can use hidden solar. If the session ends during
that check, for example because the car leaves, is unplugged or another mode
takes over, PowerSync restores the export limit and can run the check again
later. If a Tesla Start could not be confirmed, a fresh Stopped report at 0 kW
from the car, or a successful Stop, settles it. Start retries stay at most
once every five minutes.

### Tesla Powerwall export limit

Tesla reports no curtailment flag. When export reaches the gateway's site
export limit, the Powerwall throttles solar without saying so. With a paired
local gateway, PowerSync reads that limit and turns on the **Export Limit
Clamped** binary sensor while all of these hold: the site is on-grid, export is
at the limit, the Powerwall is at least 99% and not discharging, and solar is
producing. The sensor's `native_export_limit_kw` attribute shows the limit. The
sensor is unavailable when the limit is unknown, for example without a fresh
local gateway reading.

With a limit above zero, Solar Surplus already counts the capped export as
surplus and starts the car. As the car draws, the Powerwall releases the
throttled solar. On a zero-export site the grid stays near 0 with a full
battery, so there is no visible surplus. While the sensor is on, Solar Surplus
can start an idle car at its minimum current to reveal the withheld solar, and
it checks the result against fresh telemetry.

From v2.12.2213, a grid export rule of **never**, including one set by
PowerSync's curtailment, counts as zero export whatever the site limit is, as
long as the grid is actually near 0. Solar Surplus can use this without a paired
local gateway, although the sensor still needs one. While export is blocked
there is no measured surplus above what the car already uses, so the car may
stay near its minimum current.

From v2.12.2215, turn on **Raise the car's rate while export is blocked** in the
Solar Surplus settings on the PowerSync dashboard to look for that hidden solar.
It is off by default and works on Tesla Powerwall sites while the export rule is
**never** and the Powerwall is at least 99%. From v2.12.2220 it can start from
90%, as described below.

From v2.12.2218, PowerSync raises a charging car straight to its highest allowed
rate, then uses the power the grid and Powerwall supply to work out how far to
drop. Earlier versions climbed 1 A at a time. It lowers the rate:

- as soon as a fresh reading shows a shortfall of a full amp or more
- after about a minute when it is smaller but still above the allowance, which
  is three quarters of an amp's power, up to 500 W

If the first drop goes too far, it raises the rate again in steps of 1 A, 2 A,
4 A and so on, until one falls short. It then waits 20 minutes before trying the
highest rate again. Each trial can draw several kW from the Powerwall or grid
until the next reading arrives, usually for a minute or two. Once a search has
started, it carries on if the Powerwall dips slightly, down to 97%.

From v2.12.2220, the search can also start before the Powerwall is full. The
Powerwall must be at 90% or more, at least 2 points above your home battery
minimum, and charging at no more than 1 kW for about a minute. An idle car can
also be started at its minimum current, after your usual start delay. When the
Powerwall charges faster than 1 kW, ordinary Solar Surplus control already
offers that power to the car.

Slow charging does not prove that solar is hidden, so some trials will find
nothing extra. Those are spaced further apart: up to 80 minutes for a charging
car, and 1, 2, 4 hours and so on for starting an idle one. After a trial, the rate drops far enough to leave the Powerwall
charging slowly. With **Charge the car and home battery together** on, the search still waits for 99%,
because that setting reserves solar for the battery.

Charger, shared-circuit and Smart Schedule limits still apply. It raises the
rate only while one car is charging, and not when the car is drawing much less
than its current limit. To limit how much a trial can draw, lower the maximum
charging amps.

The sensor turns off once the car absorbs the withheld solar. If you build
your own automation on it, use it to start charging and adjust the current
from grid export. Keying the charger to the sensor's state makes it cycle on
and off.

### Powerwall calibration

During a Tesla Powerwall calibration the gateway discharges the battery on its
own, then recharges it, and ignores charge commands until it finishes. While
PowerSync's **Calibration Active** sensor is on, Solar Surplus treats that
discharge as available for the EV instead of exporting it, and the battery
minimum and pause thresholds do not apply because they cannot protect the
battery while Tesla drains it. The export limit above still applies: if
exporting is worth more than your limit, the energy is exported. The EV only
takes power that is actually being exported, so this never charges the car from
the grid. Normal battery thresholds return when the calibration alert clears.

If Home Assistant has more than one location tracker for the same Tesla,
PowerSync uses the latest report for that car when deciding whether it is home.

The setting survives restarts and stays synchronized with app changes. It is
off by default on installations without a saved Solar Surplus setting and is
unavailable while automation storage is not ready. Configure your EVs and
chargers before enabling it.

Use **Solar Charging** in a vehicle's charging settings to include that vehicle
in automatic Solar Surplus. The setting is in the mobile app and, from
v2.12.2192, under **Car settings** on the Home Assistant EV panel, together with
the car's priority, minimum and maximum charge rate in amps, phases and voltage.
Both places
edit the same saved settings. A Tesla marked **Not saved yet** has no saved
settings: check the values and select **Save** to set it up. Turning it off ends the
vehicle's Solar Surplus session on the next control update. Check the vehicle
or charger power reading to confirm charging has stopped.

```yaml
action: switch.turn_on
target:
  entity_id: switch.power_sync_solar_surplus_ev_charging
```

### Tesla Start waiting for fresh charging data

While Solar Surplus remains eligible, PowerSync waits at least five minutes
between Tesla Start recovery attempts. A retry requires the configured sustained
surplus. PowerSync clears the pending state when fresh vehicle data confirms
charging or when the plan ends. A Tesla can come online before its next fresh
charging-state report arrives.

For a Tessie recovery already bound to the car in Home Assistant, PowerSync can
use that car's Wake button. It checks for a new charging-state report from the
same car before attempting Start.

During charging, Solar Surplus tracks the current it sent after Home
Assistant's Tesla current limit. If that limit rises and surplus still
supports a higher current, PowerSync can request the increase.

When Tesla Fleet and Teslemetry report different locations for the same car,
manual charging checks the newest report. If equally recent reports disagree,
an away report blocks the request.

### Battery-powered charging near zero grid flow

Scheduled charging with no grid import holds its rate while the home battery keeps measured grid flow within the configured tolerance. Small fluctuations inside that tolerance do not reduce the rate repeatedly. Inverter capacity limits and reductions for grid imports above tolerance still apply.

If a Tesla stops charging during a Scheduled window and then goes quiet (for example, it falls asleep), Scheduled no longer holds the session until the window ends. Fifteen minutes after its last Start, if the car's last report is Stopped and no reading shows it drawing power, Scheduled releases the session without sending Stop. On the next cycle it checks the window and price again and can start the car. It retries at most once every 15 minutes.

If a Tesla finishes charging at its own charge limit during a Scheduled window, the car reports Complete. Once a current report shows Complete with no draw, Scheduled releases the session without sending Stop, and it also releases the home battery hold. It does not start the car again while it reports Complete. If you raise the charge limit, Scheduled can start it on the next cycle.

### Price Level charging on a shared Sigenergy AC charger

After PowerSync confirms the first EV was unplugged and ends its charging session, it evaluates the next EV connected to that charger against the current Price Level settings. You can leave Price Level enabled between cars.

### Zaptec and Price Level charging

When Price Level is enabled, **PowerSync controls charging** applies your price limit to Zaptec-authenticated starts too. **Allow hands-off external charging** leaves those sessions alone until unplugged. A Zaptec session reporting charging at 0 W is still waiting for the car to draw power. Pending Price Level commands keep battery protection while PowerSync checks the charger. If current control is refused after updating, reconnect Zaptec in PowerSync's Home Assistant integration options to refresh the installation linked to the charger. See the [EV charging guide](https://github.com/bolagnaise/PowerSync/blob/main/docs/ev-charging.md#zaptec-price-level-charging).

### EV SoC sensors with OCPP

A single OCPP charger can reuse **EV battery SoC sensor** and **Fallback EV battery SoC sensor** from EV Charging options with **Enable generic charger** off. Both sensors must describe the same car. Native OCPP SoC takes priority; unavailable or invalid readings fall back to those sensors. The EV display, Smart Schedule and target-SoC checks share the resolved value. Multiple OCPP chargers are not assigned the global sensor pair automatically. See [EV SoC setup and limitations](https://github.com/bolagnaise/PowerSync/blob/main/docs/ev-charging.md#ev-soc-sensors-with-ocpp).
