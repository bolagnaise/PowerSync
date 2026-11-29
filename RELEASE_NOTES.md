<!-- release: v2.12.1884 -->

## Scheduled charging lets go of a Tesla that finished at its limit

When a Tesla reached its own charge limit during a Scheduled window, it reported Complete. Scheduled kept the session until the car was unplugged or the window ended, and kept holding the home battery for a car that was drawing nothing. Optimiser grid charging was refused during that time.

Scheduled now releases a car once a current report shows Complete with no draw. It does not send Stop. While the car still reports Complete, Scheduled won't start it again or hold the home battery. If you raise the charge limit, Scheduled can start the car on the next cycle. Update through HACS and restart Home Assistant.
