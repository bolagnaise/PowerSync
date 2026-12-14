<!-- release: v2.12.2113 -->

## Your own Tesla rate plan now ends a stuck restore

When Tesla won't keep the tariff PowerSync sends back after a force charge or discharge, you can enter your own rate plan in the Tesla app. PowerSync previously treated that plan as unknown and kept waiting, which held all battery control, Local V1R included.

PowerSync now recognises a rate plan it didn't write as your choice:

- It stops waiting, leaves your plan in place and releases battery control straight away.
- The normal tariff sync then takes over again. With Amber, your live prices replace the manual plan at the next sync.
- PowerSync's own tariffs (force charge, force discharge and its Amber tariff) never count as your plan.

The log shows `Native Max tariff cleanup released: the site's rate plan was changed outside PowerSync`.

Update through HACS and restart Home Assistant.
