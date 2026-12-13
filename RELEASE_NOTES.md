<!-- release: v2.12.2101 -->

## Smart Schedule no longer stops a charging car just before its planned window

Smart Schedule replans every few minutes, and a replan can move the start of the next planned charging window by a minute or two. A car that was already charging at the end of one window could be stopped with "Waiting for planned deadline window at 04:20 (0.0h)" and then had to be started again. If the car refused that restart, the planned overnight charge was lost. A charge that is already running now continues into a planned grid window that starts within 15 minutes, as long as the current price is no higher than the window's price and grid charging is allowed. A car that is not already charging still waits for the window.

When a Tesla start is refused before the command is sent, the Home Assistant log and the EV status now say why. Before, the log only said "no reason recorded".

Update through HACS and restart Home Assistant.
