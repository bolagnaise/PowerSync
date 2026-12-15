<!-- release: v2.12.2115 -->

## Solplanet solar curtailment fixes

Thanks to browny0 for these Solplanet fixes.

- The Solar Curtailment status no longer sits on "Pending" when your prices come from Localvolts, AEMO, Flow Power, Octopus or your tariff schedule. It now uses the same feed-in price PowerSync uses to decide when to curtail, and updates as soon as Localvolts prices change.
- Solplanet meter export limits restore reliably after curtailment ends. Small changes the meter makes on its own, such as firmware rounding or live readings, no longer block the restore, and your original export limit settings are put back exactly, including if your meter was already set to zero export.

Update through HACS and restart Home Assistant.
