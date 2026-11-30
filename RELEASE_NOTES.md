<!-- release: v2.12.1902 -->

## Scheduled charging no longer flips the home battery once the car is full

With **Preserve home battery** on, a car that had already reached its charge limit during the Scheduled window made PowerSync switch the battery's no-discharge hold on and off every 30 seconds. On Tesla Powerwall this moved the backup reserve up and down each cycle and could leave a battery settings update unconfirmed, which then blocked further battery changes until recovery. Scheduled charging now asks for the hold only when it is actually starting the car, so a full car leaves the battery under normal optimizer control.

Update through HACS and restart Home Assistant.
