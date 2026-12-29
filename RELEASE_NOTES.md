<!-- release: v2.12.2248 -->

## Planned Powerwall exports no longer pause partway through

On Powerwalls using Tariff control, a planned evening export could stop for a few minutes at a time while the plan still wanted to export.

- PowerSync gave each export an early stop time to protect your reserve, then couldn't move it later. Each new plan can now extend a running export, and the reserve limit still applies.
- If a new export has to wait for the Powerwall to settle after the last one, it now starts as soon as that finishes instead of at the next 5-minute plan.
- A 5-minute gap at the same export price no longer stops an export that is about to continue.

If Home Assistant stops completely during an export, the Powerwall can keep exporting for up to an hour past the planned end. It still stops at the reserve set for that export.

Force charge is unchanged.

Update through HACS and restart Home Assistant.
