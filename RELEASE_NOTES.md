<!-- release: v2.12.2272 -->

## Powerwall: the first 0 W hold after a restart no longer fails while switching to Tesla's cloud

This affects paired Powerwalls on firmware that refuses local battery commands, such as 27.2.0, where PowerSync sends those commands through Tesla's cloud instead.

After Home Assistant restarts, the first battery command is refused locally before PowerSync switches to the cloud. If that switch took more than a few seconds, a 0 W hold or a fixed battery power request stopped before reaching the cloud, because its Powerwall reading was too old. A full battery could then supply the home until the next try. PowerSync now takes a fresh reading and sends the command through the cloud in the same attempt.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a real Powerwall.
