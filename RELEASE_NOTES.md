<!-- release: v2.12.1971 -->

## Price Level: Limit grid import now applies while the car is already charging

If you turned on **Limit grid import** while Price Level was already charging the car, PowerSync kept charging at the same rate and went on importing from the grid. The setting only took effect at the next charging start. Price Level now applies the change on its next check, within about 30 seconds: the car runs on solar and the home battery and slows down when that isn't enough. Turning the setting off also takes effect straight away.

## Hands-off external charging toggle no longer times out in the app

Switching a car between **Allow hands-off external charging** and PowerSync control saved straight away, but Home Assistant then rebuilt the car's Smart Schedule plan before replying. On slower hosts that took longer than the app waits, so the app showed a timeout even though the change had been saved. That rebuild is now skipped for this setting, because it can't change the plan.

Update through HACS and restart Home Assistant.
