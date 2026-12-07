<!-- release: v2.12.2006 -->

## Tesla Fleet charging recovers without a manual step

When PowerSync couldn't confirm a charging command sent through the Tesla Fleet integration, the car could stay on **Charging control paused** until you ran a recovery action. PowerSync now checks the car itself and resumes control once it confirms the car has stopped charging.

The check doesn't wake the car, so a sleeping car recovers after it next wakes. Update through HACS and restart Home Assistant.
