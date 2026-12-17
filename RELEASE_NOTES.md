<!-- release: v2.12.2135 -->

## Tesla force charge now starts grid charging on sunny mornings

When the optimiser started a Tesla force charge while the battery was already charging from spare solar, PowerSync assumed the charge had begun. It skipped the step that wakes the Powerwall up, so the gateway could keep charging from solar only and never start the planned grid charge, even though the new tariff showed in the Tesla app.

PowerSync now only skips that step when the battery is actually drawing from the grid. Update through HACS and restart Home Assistant.
