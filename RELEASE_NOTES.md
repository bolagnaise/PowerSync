<!-- release: v2.12.2178 -->

## A refused Powerwall force charge now charges with a 100% backup reserve

- **Change in behaviour (Tesla):** if the optimiser's force charge is refused (for example "No grid import headroom", a failed command or an unreachable gateway), PowerSync now sets the backup reserve to 100% so the Powerwall still charges from the grid. It retries the force charge every 15 minutes.
- Your own backup reserve is restored when the charge slot ends. The restore is retried every cycle until the Powerwall confirms it, and a restart restores your configured reserve, never the temporary 100%.
- The fallback is skipped when PowerSync can't be sure of restoring your reserve (reserve unknown, your reserve already 100%, or the 100% write isn't confirmed), in monitoring mode, during a grid-charge blackout, once the grid-charge SOC cap is reached, and within about 16 minutes of a demand-charge window.

Update through HACS and restart Home Assistant.
