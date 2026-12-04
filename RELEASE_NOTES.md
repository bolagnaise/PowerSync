<!-- release: v2.12.1976 -->

## Powerwall targets ride out a missed gateway reply

A Powerwall charge or discharge target could stop partway through when the gateway didn't answer a single routine reading on the local network. The command already sent is still in force for a few more seconds, so PowerSync now waits and reads again before it runs out. If the gateway misses two readings in a row, the target still stops as before.

## Charge to % with grid charging off

With grid charging turned off, **Fixed power** charging and **Charge to %** no longer refuse to start. They charge from spare solar only, up to the watts you set, and the battery idles when there's no spare solar. PowerSync never turns grid charging on for these targets. If PowerSync can't confirm whether grid charging is on or off, the target is refused as before. Solar that exports beyond the charge no longer stops it either; a hard export limit set on the gateway still applies.

## Battery targets from Home Assistant scripts

The **power_sync.dispatch_battery_power** action now works from a Home Assistant script with just the watts and the duration. Add `output_mode: up_to` for **Discharge up to**, or `target_soc` to stop at a battery level. **power_sync.stop_battery_dispatch** with no options stops the active target. A script started by an automation counts as automatic, so Monitoring Mode blocks it. See the Services Reference wiki page for an example.

Update through HACS and restart Home Assistant.
