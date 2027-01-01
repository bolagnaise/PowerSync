<!-- release: v2.12.2269 -->

## Smart Optimization: overnight exports can run closer to your Minimum discharge level

This affects sites with Auto-apply optimizer reserve turned on.

Auto-apply adds the energy your home needs until the next charge to your Minimum discharge level. Two things made the plan keep more than that:

- Where later home use would cost more to import than the export earns, the same overnight home use was held back twice.
- With more than one export window in a night, the floor for the first window was also used for the later ones, even though your home had already used part of that energy.

Later windows in the plan now only keep what your home still needs before the next charge, so the battery should finish the night closer to your minimum. Calculated Reserve still shows the floor for the export window in front, so it can look the same in the daytime. Your Minimum discharge level and hardware backup reserve are unchanged.

PowerSync also no longer holds a low battery for an export window it could not export into.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a live system.
