<!-- release: v2.12.2014 -->

## A Tesla that isn't charging no longer blocks battery export for hours

With the Tesla Fleet integration, PowerSync could keep charging power reserved for a car that wasn't charging, or wasn't even plugged in. Powerwall export then stayed blocked with **Car charging, battery held** until you ran **Recover EV charging headroom** yourself.

PowerSync now checks the car about two minutes after its last charging command and clears the reservation once the car confirms it has stopped. If it can't confirm that, it keeps trying, up to an hour apart. It doesn't wake the car, so one that is already asleep is cleared after it next wakes up.

Update through HACS and restart Home Assistant.
