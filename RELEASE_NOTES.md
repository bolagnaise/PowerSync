<!-- release: v2.12.1994 -->

## No more repeated "charge complete" notifications

With Solar Surplus charging, a Tesla that had finished charging could trigger the "charge complete — checking other vehicles" notification over and over. This happened because Tesla sometimes reports a charge as complete one percent below its limit, so PowerSync kept trying to restart the car and then stopping it again. PowerSync now leaves a car alone once Tesla reports its charge complete, and sends the notification once per completed charge. Update through HACS and restart Home Assistant.
