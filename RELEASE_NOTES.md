<!-- release: v2.12.2158 -->

## Optimiser keeps its plan with Disable Idle on

With Disable Idle switched on, a car charging from the grid could still make the optimiser drop its whole plan and stop a planned grid charge, such as a free-power window. PowerSync now keeps the plan and counts the battery's real share of the car's charging instead.

## Notice when an overnight update fails

If the scheduled overnight PowerSync update can't install, Home Assistant now shows a Repairs notice with the reason, so you know you're behind. It clears after the next overnight check goes through.

Update through HACS and restart Home Assistant.
