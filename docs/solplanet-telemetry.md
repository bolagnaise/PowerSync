# Solplanet telemetry

Install and configure the [Solplanet Home Assistant integration](https://github.com/calvinbui/home-assistant-solplanet) first. In PowerSync setup, select **Solplanet**, then choose **Solplanet integration — monitoring only** and the upstream integration entry. The connection profile can also be changed under battery connection settings.

Enter the battery's usable capacity in kWh and its maximum charge and discharge powers in kW during Smart Optimization setup. Use the battery's specifications rather than assuming they match the inverter rating. These values are planning inputs, not commands; you can change them later in Smart Optimization settings.

PowerSync discovers the selected entry's battery state of charge and power, PV power and meter power. State of health and grid load power are optional. If grid load power is absent or unavailable, PowerSync estimates site load from solar plus grid import plus battery discharge. Compare the readings and sign conventions with your actual system.

This first connection profile is strictly monitoring-only: PowerSync does not issue Solplanet battery schedule, reserve or meter-control writes. Battery control, PV-aware export and meter curtailment are separate follow-up changes. If a required telemetry entity becomes unavailable, the energy update fails rather than inventing a zero value.
