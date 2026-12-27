<!-- release: v2.12.2227 -->

## Powerwall keeps your own backup reserve after a hold

To hold the battery, PowerSync temporarily raises the Powerwall backup reserve to the current battery level. After a hold longer than about 20 minutes, PowerSync could mistake that temporary value for your own setting. For example, a 5% reserve could become 33%, and PowerSync would keep restoring 33% and leave less energy available for the home or export.

PowerSync now remembers the values it used for its own holds. If one is still showing after the hold ends, it puts your reserve back.

- A reserve you change in the Tesla app is still picked up.
- If your reserve is wrong now, set it once in PowerSync after updating.

## Clearer log message for small planned charges

When a very small planned battery charge is held back beside a charging car, the log now gives the real reason instead of blaming the mains limit. Charging behaviour is unchanged.

Install the update and restart Home Assistant. There is nothing to turn on.
