<!-- release: v2.12.2088 -->

## Powerwall: Tariff charging no longer blocked by Solar Surplus on sites without an import limit

With Preferred battery control set to Tariff, a Solar Surplus or other PowerSync-managed EV session could stop every battery grid charge, from the optimiser or a manual Force Charge, with "Cloud tariff charging cannot reserve shared EV headroom". The reservation behind it could also remain after the car stopped, so charging stayed blocked.

That refusal protects a site import limit. When the gateway reports no import limit, **Maximum grid import** is unset or 0 and no Home Power mains limit is set, there is nothing to protect, so Tariff charging now goes ahead beside the car. Sites with any import limit, or whose gateway limit cannot be read, keep the existing protection. Update through HACS and restart Home Assistant.
