<!-- release: v2.12.1985 -->

## Backup reserve: no false error in the Actions tool

Running `power_sync.set_backup_reserve` from Developer Tools → Actions showed "Failed to process the returned action response data, expected a dictionary" on GoodWe, FoxESS, Sungrow, SigEnergy and other non-Tesla batteries, even when the reserve was written and read back. The action now returns a result with `success` and `error` for every battery brand, so the Actions tool shows whether the inverter confirmed the change.

If the inverter does not confirm a reserve change, PowerSync no longer saves that value as your hardware backup reserve. Update through HACS and restart Home Assistant.
