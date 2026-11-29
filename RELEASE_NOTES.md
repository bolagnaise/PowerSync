<!-- release: v2.12.1892 -->
## Scheduled EV charging uses your current Generic Charger switch

If you had replaced the **Charger switch entity** in the Generic Charger settings, scheduled starts could still try the old entity saved in the charging app's vehicle profile. Charging then failed with `Generic charger start: invalid switch entity …` even though the manual Start button worked. Smart Schedule, Scheduled, optimizer and solar-surplus charging now always use the switch, amps, status and power entities set in the Generic Charger settings. Update through HACS and restart Home Assistant.
