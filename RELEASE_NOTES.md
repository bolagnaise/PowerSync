<!-- release: v2.12.2170 -->

## Fewer Powerwall writes after a Home Assistant restart

After a restart, PowerSync puts a Tesla Powerwall into self-consumption and restores your backup reserve. The first optimizer check a few seconds later then sent the same operation mode and backup reserve changes a second time, so the Tesla app showed two sets of settings changes even when nothing needed to change. That first check now reads the Powerwall's mode and reserve back and writes again only if they differ.

This affects Tesla Powerwall systems using the optimizer. Update through HACS and restart Home Assistant.
