<!-- release: v2.12.2045 -->

## Stop sending repeated Stop commands to a stopped Tesla

A plugged-in Tesla that PowerSync has already stopped can still use a little power, for example for air conditioning. Solar Surplus charging could mistake this for charging and send Stop every 30 seconds. Those commands could keep the car on **Charging control paused**.

PowerSync now leaves the car alone while it reports that charging has stopped and only uses a small amount of power. Update through HACS and restart Home Assistant.
