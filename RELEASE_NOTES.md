<!-- release: v2.12.2206 -->

## Price-Level Charging takes over a car that is already charging

With a generic charger, Price-Level Charging could repeatedly report **Failed to start** when the car had already begun charging on plug-in. This mostly affected chargers controlled through a car integration that updates only every 15 to 30 minutes, such as Hyundai or Kia. PowerSync waited for a new reading that could not arrive in time, then asked the charger to stop.

If the charger is already on and its latest reading, up to 60 minutes old, shows the car charging, PowerSync now takes over straight away. The car keeps charging, and PowerSync applies your price limits from there.

Update through HACS and restart Home Assistant.
