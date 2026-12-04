<!-- release: v2.12.1970 -->

## Powerwall and EV charge together when you have no import limit

If your Tesla Gateway has no site import limit and PowerSync's **Maximum grid import** is unset or 0, PowerSync no longer refuses to charge the Powerwall while it is also charging your car, for example during a free or cheap Smart Schedule window. Before, the battery charge was refused with `managed_ev_ownership_present`, and the Powerwall fell back to powering the car from the battery instead of the grid. With no limit set anywhere, managing your total import is up to you, so PowerSync no longer holds back the battery charge or the car's charging rate.

Sites with an import limit work as before. A Gateway limit (which you can set under **Controls → More controls → Site limits**) is shared between the battery and the car. A limit set only in PowerSync still needs Local V1R control for the battery, because Tesla's full-rate charge can't be held under it.

Update through HACS and restart Home Assistant.
