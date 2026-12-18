<!-- release: v2.12.2140 -->

## Battery output automations no longer fail during a battery control handover

A Battery output automation could fail with "battery output unavailable" when it fired just as another battery control ended, for example a 21:00 automation that ran while PowerSync was still restoring Tesla settings after a forced discharge expired. The automation was not tried again.

PowerSync now retries the automation on each 30-second automation check for up to 5 minutes until the previous control has been released. It then runs for the time left in its original duration. Other refusals still fail straight away with the automation error notification. This affects Tesla Powerwall systems using Battery output automations. Update through HACS and restart Home Assistant.
