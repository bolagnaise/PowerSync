<!-- release: v2.12.2111 -->

## A stuck force tariff no longer blocks battery control

After a force charge or discharge that used the Tariff route, PowerSync puts your normal tariff back before it controls the battery again. Two things could stop that restore from ever finishing, and PowerSync then held all battery control, Local V1R included, until it did.

**A leftover force tariff is now replaced.** If the Powerwall still held a force tariff from an earlier PowerSync session (for example `DISCHARGE_10`), the restore waited for it without ever sending your normal tariff. Restore Normal stayed on "Restoring…" and Tesla's settings history showed no change from PowerSync. PowerSync now recognises its own leftover force tariff and replaces it with your live Amber tariff.

**Local V1R keeps working when Tesla won't accept the tariff.** When Tesla's rate-plan service stops accepting changes (the Tesla app shows an `OpticasterExe` alert, and your own rate-plan edits don't stick), the restore can't finish. With **Local V1R** selected, PowerSync now works around it:

- If only the tariff is left and Tesla still hasn't confirmed it after 15 minutes, PowerSync switches the Powerwall to **Self-Powered**. Self-Powered ignores the stuck tariff, so it can no longer drive the battery.
- Local V1R battery control and the optimiser then carry on. Tariff forcing stays off, and low-SOC exports that would need it are skipped.
- PowerSync stops the regular 5-minute price uploads and retries the tariff every 10 minutes instead, so it doesn't keep hammering Tesla while its service is failing.
- Once Tesla accepts the normal tariff, PowerSync puts the Powerwall back in the mode it was in (for example Time-Based Control). If you changed the mode yourself in the meantime, PowerSync leaves your choice alone.
- Reloading PowerSync works again during this time. Until Tesla recovers, Tariff and Automatic control can't be selected.

The log shows `Native Max tariff restore parked` when the workaround starts and `Native Max restore completed` once Tesla has accepted the tariff. Monitoring Mode must be off for the restore to run.

Update through HACS and restart Home Assistant.
