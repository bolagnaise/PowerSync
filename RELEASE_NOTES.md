<!-- release: v2.12.1984 -->

## GoodWe: Auto restored after exports on the Home Assistant connection

With the *Home Assistant GoodWe telemetry and EMS control* connection, PowerSync's exports reached the inverter, but the commands that end or change them did not. Returning to self-consumption after an export window, Restore Normal, Self-Use, backup reserve changes and manual force charge or discharge went to the Tesla control path and failed with "Missing Tesla site ID or token". After an export window the inverter stayed in its export mode, which holds a set grid export. The next morning, solar went to the grid instead of charging the battery until EMS mode was set to Auto by hand.

These commands now go to the GoodWe inverter on that connection. When an export ends, PowerSync sets the EMS mode back to Auto and resets the EMS power limit. Backup reserve changes set the inverter's on-grid depth of discharge. The GoodWe direct IP connection is unchanged.

Update through HACS and restart Home Assistant. No settings change is needed.
