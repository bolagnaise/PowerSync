<!-- release: v2.12.1928 -->

## Controlled Calibration now actually plans its drain

With **Controlled calibration** on, the optimiser was given drain and refill targets it treated as hard limits. Whenever they clashed with something else in the plan, the plan couldn't be solved, so PowerSync threw the targets away and planned as if no calibration was running. On some sites that happened on every cycle. The targets are now goals the plan works towards, so the drain and refill are planned, and each cycle needs only one solve.

While the battery is draining for a calibration, PowerSync now lowers its optimiser reserve to the drain target (10%) so the battery can actually get there. The normal reserve comes back once the battery is drained or the calibration ends. The reserve is only lowered when a refill is scheduled. You get a push notification when the reserve is lowered and when it's restored, and the **Controlled calibration** row on the dashboard shows the temporary reserve, the drain target and the refill window. The hardware backup reserve isn't changed.

## Fewer false "reserve did not verify" warnings

Tesla's cloud can take more than a few seconds to report a new backup reserve. PowerSync now keeps checking for about a minute before calling a reserve change unverified, so correct changes are no longer reported as failures.

Update through HACS and restart Home Assistant.
