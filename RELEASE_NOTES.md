<!-- release: v2.12.2167 -->

## Force charge no longer fails while the last session settles

Starting a force charge right after an earlier one ended could fail with an error, because the Powerwall was still settling from the previous session. A force charge you start now waits up to 2 minutes for that settling to finish, then starts at the full rate. Optimiser requests still retry on their next cycle as before. A newer request, such as Restore Normal, still takes over straight away.

## Smart Schedule shows when a car is held at 0 A

When Smart Schedule's grid controller holds a plugged-in car at 0 A (for example because the home battery is using all of the grid import limit), the status now reads "waiting" with the reason. Before, it kept saying "charging" while the car sat stopped.

Update through HACS and restart Home Assistant.
