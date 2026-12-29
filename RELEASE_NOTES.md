<!-- release: v2.12.2250 -->

## Planned Powerwall charging no longer pauses partway through

On Powerwalls using Tariff control, a planned grid charge could stop for about 5 minutes while the plan still wanted to charge. The Powerwall ran the house in the meantime.

- Each new plan can now move the stop time of a running charge later. Before, the charge ended at its first stop time.
- If a new charge has to wait for the Powerwall to settle after the last one, it now starts as soon as that finishes instead of at the next 5-minute plan.
- A 5-minute gap in the plan no longer stops a charge that is about to continue at the same or a higher price. If the plan gives that gap to a car, the charge still stops.

If Home Assistant stops completely during a charge, the Powerwall can keep charging for up to an hour past the planned end. The time added by this update stays at the planned price or cheaper.

## Fixed a planning error near a car's home battery limit

When the home battery was just above the minimum level set for car charging, the optimiser could fail to finish its plan and use an earlier version instead. It now completes the plan.

Update through HACS and restart Home Assistant.
