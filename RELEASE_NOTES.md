<!-- release: v2.12.2237 -->

## Evening exports no longer drop out of the plan part-way through

PowerSync only sells stored energy for more than it cost you. When it can't tell where some of that energy came from, it prices it at your usual import rate. That share could grow during an export, and at a low feed-in rate the average cost could pass the export price and cancel the rest of the evening's export.

- Energy of unknown origin now counts towards your reserve first, because your reserve isn't sold. Only the part above your reserve raises the cost.
- The record of solar and grid energy in your battery now stays accurate through a long discharge, even though the battery level updates in steps behind the power readings.

Your reserve, export limits and Block battery export work as before, and there are no settings to change. Update through HACS and restart Home Assistant.
