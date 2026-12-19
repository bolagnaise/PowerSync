<!-- release: v2.12.2144 -->

## Optimiser no longer drops its whole plan when a car charges from the grid

With Cost Neutral on, a car allowed to charge only from the grid could make the optimiser show "degraded" and fall back to just holding the battery for the whole day, skipping planned charges such as free-power windows. One future time slot showed the battery feeding that car, which isn't allowed, and that one slot threw out the plan.

PowerSync now holds the battery in those slots, so the car charges from the grid as planned and the rest of the plan stays in place.

## Changing the Tesla backup reserve no longer fails after a force charge

Right after a force charge ended, setting the backup reserve could fail with an error while PowerSync waited for the battery to stop charging. Your reserve change now goes through straight away.

Update through HACS and restart Home Assistant.
