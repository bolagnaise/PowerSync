<!-- release: v2.12.2200 -->

## Unfinished Powerwall settings changes stay protected after re-pairing

If you paired your Powerwall again while an older settings change was still waiting to be recovered, finishing a newer change (including tapping **Confirm new gateway**) could make PowerSync stop protecting against the older one until Home Assistant restarted. PowerSync now keeps settings and site limits paused until you have dealt with the older change.

This applies to locally paired Powerwalls. If Site limits says a Powerwall settings change is unresolved, run **PowerSync: Recover Powerwall local settings under supervision** with **inspect**, then **resume**.

Update through HACS and restart Home Assistant.
