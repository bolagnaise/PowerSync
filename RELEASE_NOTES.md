<!-- release: v2.12.1956 -->

## Powerwall V1R Components sensor no longer fills the Home Assistant database

**V1R Components** used to update its timestamp on every local Powerwall poll (every 2 seconds). Each update added a recorder row, which on some systems came to hundreds of thousands of rows and more than 100 MB.

It now updates at most once a minute, and still changes straight away when it becomes unavailable or recovers. PowerSync optimisation and control never used this sensor's history, so nothing else changes. Rows already recorded expire under your normal recorder retention.

## Tesla BLE: a Start the car refuses is no longer retried as unconfirmed

When the car refused a BLE Start, for example with `requested` while it was already asking for charge but the charger supplied no power, PowerSync recorded an unconfirmed Start, held it for command recovery and kept re-sending Start every few minutes.

With the updated PowerSync companion firmware, which adds the `sensor.<prefix>_powersync_command_result` entity on the Charger's ESPHome device, the attempt is now recorded as refused and no recovery hold is created. The EV status shows the reason, for example `car refused Start: requested`. Automatic control waits 15 minutes before asking that car again, and a Start you press yourself is still sent straight away. Bridges without that entity behave as before.

Update through HACS and restart Home Assistant.
