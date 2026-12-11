<!-- release: v2.12.2074 -->
## Home Load: a Wall Connector used as a generic charger is counted once

If you set up the generic charger with the power sensor of a Tesla Wall Connector that your Powerwall also reports, PowerSync could treat them as two separate chargers. While the car charged, the same power was subtracted from Home Load twice, so Home Load often read 0 kW. PowerSync now recognises the Wall Connector's own Home Assistant device and counts the car once.

This applies when the generic charger's power, status, switch or current entity belongs to the Wall Connector device in Home Assistant. A power sensor that is not linked to that device, such as an unlinked template sensor, is still treated as a separate charger. Update through HACS and restart Home Assistant.
