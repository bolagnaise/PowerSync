<!-- release: v2.12.2147 -->

## Powerwall no longer stays stuck restoring after a Tesla outage

If the Tesla cloud stopped responding while PowerSync was handing a Powerwall back from a force charge or discharge, the step that puts your normal tariff back could be accepted by Tesla without ever showing up. PowerSync then waited for it indefinitely. Battery mode showed restore pending, new battery control stayed blocked, and restarting or reloading did not clear it.

When Tesla still shows PowerSync's temporary force tariff, PowerSync now sends your normal tariff again and finishes the restore. If you have since set your own rate plan in the Tesla app, PowerSync leaves it in place and finishes without overwriting it. This applies to Powerwall sites that do not use Amber live tariff sync.

Update through HACS and restart Home Assistant.
