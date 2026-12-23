<!-- release: v2.12.2189 -->

## Normal battery controls return after leaving Amber Smart Shift

If you switched from Amber Smart Shift battery control to another battery connection, such as the Tesla API, the PowerSync dashboard kept showing the **Amber battery** card with "Unavailable" entries instead of the normal battery controls.

PowerSync now removes the leftover Smart Shift entities when it starts, so the normal controls come back. Amber pricing entities are not affected, and nothing changes if you still use Smart Shift.

Update through HACS and restart Home Assistant, then refresh the dashboard.
