<!-- release: v2.12.2209 -->

## Clearer battery health note when a Powerwall drops out

When the source did not report every pack separately, the Battery Health card said the capacity "includes all" of them. That could be wrong. If a Powerwall gateway leaves a unit out of its site total, the capacity shown is only for the remaining units, so health looks low even though no battery has worn out.

The note now says that the capacity is the site total from the source and can leave out a pack that has dropped out. Only the wording has changed. The capacity and health figures are calculated as before.

Update through HACS and restart Home Assistant, then refresh the dashboard.
