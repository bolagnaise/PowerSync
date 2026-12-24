<!-- release: v2.12.2199 -->

## Powerwall settings recovery works again after re-pairing

If you had already recovered an unfinished Powerwall settings change and later paired the Powerwall again, PowerSync blocked settings and site limits, then refused to recover that change a second time. **Confirm new gateway** kept failing, and the plan could stay at 0 W grid export.

- You can now run **PowerSync: Recover Powerwall local settings under supervision** again for the new pairing. Run **inspect** first, then **resume**.
- Site limits now names this action when an unfinished settings change is blocking it.

This applies to locally paired Powerwalls. Nothing is recovered automatically: an administrator must still accept the risk that the earlier change could apply later. After recovering, tap **Confirm new gateway** in Site limits.

Update through HACS and restart Home Assistant, then refresh the dashboard page.
