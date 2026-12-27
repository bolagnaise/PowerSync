<!-- release: v2.12.2226 -->

## Solar Surplus no longer over-corrects after one dip

With a Tesla on Bluetooth, a short dip in spare solar could take the car from 32A down to 5A within about 20 seconds, even when a much smaller cut was enough. It then stayed low for up to a minute before recovering.

This happened because the car reports its new rate within seconds, but the home's power reading can be up to a minute old. PowerSync kept reacting to the same old reading and lowered the car again each time.

PowerSync now takes into account the power the car has already given up, so one reading leads to one cut. If the next reading still shows too little solar, the rate drops again as before.

- The car can still slow down when spare solar really falls.
- This applies when PowerSync can read how much power the car is drawing.

Install the update and restart Home Assistant. There is nothing to turn on.
