# Solplanet battery

Install and configure the [Solplanet Home Assistant integration](https://github.com/calvinbui/home-assistant-solplanet) first. Select **Solplanet**, then choose **Solplanet integration — monitoring only** in [Battery connection method & sensors](Connection-Methods). Select the upstream integration entry for the site.

PowerSync discovers battery state of charge and power, PV power and meter power. State of health and grid load power are optional. If grid load power is absent or unavailable, PowerSync estimates site load from solar plus grid import plus battery discharge. Compare the readings and sign conventions with your actual system.

This connection profile is strictly monitoring-only: PowerSync does not issue Solplanet battery schedule, reserve or meter-control writes. If a required telemetry entity becomes unavailable, the energy update fails rather than inventing a zero value. Verify readings against the upstream integration and measured power before relying on them.
