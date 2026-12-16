<!-- release: v2.12.2127 -->

## Charge By Time no longer cancels exports when the plan lands just short of the target

With Charge By Time on, the optimizer sometimes could not settle the battery modes for the plan. If the final plan then reached the deadline a fraction of a percent below the target (for example 99.48% against 99.5%), PowerSync discarded the whole plan and switched to a self-consumption hold. That cancelled any export in progress and dropped every planned grid-charge window. The log showed `Optimization complete (self_consumption_hold ...)` right after "command-mode projection did not converge".

PowerSync now keeps that plan, so exports and grid charging toward the Charge By Time target continue. Update through HACS and restart Home Assistant.
