<!-- release: v2.12.1955 -->

## Battery grid charging and EV charging stay within your mains limit

Battery grid charging from the optimizer could stack on top of a charging car and push total site import well past the **Mains limit per phase** set in Home Power. On a 40 A supply that was enough to trip the main breaker.

- When a Mains limit is set, battery grid charging is now sized to the room left after live home and EV load, on systems where PowerSync sets the charge power (for example a locally controlled Powerwall).
- Dynamic EV charging no longer raises the car twice from the same delayed Tesla site reading. It waits for a reading taken after its last rate change before adding more current, and it still lowers the rate straight away when the site is over the limit.

Update through HACS and restart Home Assistant.
