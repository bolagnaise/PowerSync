<!-- release: v2.12.1951 -->

## Price-Level charging no longer keeps the home battery blocked after you unplug

With a generic charger and **Preserve home battery** on, unplugging during a Price-Level session, or another mode such as Solar Surplus taking over the charger, could leave Price-Level thinking it was still charging. The home battery then stayed in `no_discharge` and the house ran from the grid until Home Assistant restarted. The log also repeated `EV stop blocked ... expected price_level_opportunity, found solar_surplus` every 30 seconds.

Price-Level now notices when its session has ended or belongs to another mode. It stops retrying the stop and releases its battery hold. While Price-Level still runs the session, the hold works as before.

Update through HACS and restart Home Assistant.
