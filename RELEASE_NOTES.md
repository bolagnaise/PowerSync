<!-- release: v2.12.2122 -->

## Tesla lifetime energy sensors now grow with Tesla's daily totals

For Tesla systems, the lifetime energy sensors (battery charged and discharged, solar, grid import and export, and home) used Tesla's own Lifetime figure. On some sites, Tesla's Lifetime figure grows more slowly than its Day figures. The HA Energy dashboard then showed less battery energy each day than the Tesla app, about 20–25% less in one report.

PowerSync now adds each day's totals from Tesla's Day history to these sensors, so their daily growth matches the Tesla app's Day view. The sensors continue from their current values with no jump. Energy from the last hour before midnight may be counted just after midnight. Update through HACS and restart Home Assistant.
