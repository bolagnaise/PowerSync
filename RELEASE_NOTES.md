<!-- release: v2.12.2198 -->

## Confirming a new Powerwall gateway now shows why it was refused

After a Powerwall is paired again, **Site limits** asks you to tap **Confirm new gateway**. If another battery control or a Powerwall settings change was still active, PowerSync refused and blamed a missing administrator. The message was at the bottom of the controls, so the button looked like it did nothing.

- The actual reason now appears next to the button, along with the result of each tap.
- Site limits now says that PowerSync plans with 0 W grid import and export until you confirm the new gateway.

This applies to locally paired Powerwalls in the Home Assistant dashboard. The confirmation still waits for the active control or settings change to finish.

Update through HACS and restart Home Assistant, then refresh the dashboard page.
