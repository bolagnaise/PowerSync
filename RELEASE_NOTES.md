<!-- release: v2.12.2003 -->

## Smart Schedule: cars charge faster from the home battery

When Smart Schedule charged a car from the home battery without using the grid, the car could drop to its lowest rate and stay there. It then missed the energy the plan had promised. PowerSync now raises the charging rate in steps while the home battery is covering it, up to the charger and battery limits. If the house starts importing from the grid, it slows the car again and waits five minutes before trying a faster rate.

This applies to chargers whose current PowerSync can adjust. Update through HACS and restart Home Assistant.
