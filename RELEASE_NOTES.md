<!-- release: v2.12.2207 -->

## Smart Schedule no longer winds the car down while the battery takes the extra power

When grid import was at its limit, some batteries (seen on Sigenergy) charged faster than PowerSync had planned. PowerSync slowed the car to make room, the battery took that power too, and the car was stepped down until it stopped. The car now keeps its rate while the battery is already getting more than its planned share. If import really goes over your limit, the car still slows down or stops.

## Stopping a Tesla just after it was started

When PowerSync restarted a Tesla over Bluetooth and then needed to stop it seconds later, it could rely on a "stopped" reading from before the restart and not send the Stop. It now waits for a newer reading before skipping a Stop.

Update through HACS and restart Home Assistant.
