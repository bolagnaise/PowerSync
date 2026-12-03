<!-- release: v2.12.1952 -->

## Solar Surplus no longer counts a stopped car twice on Powerwall sites

On a Tesla Powerwall site, Solar Surplus could count the car's charging power twice for a short time after the car stopped or slowed down. That made the surplus look larger than it was, so PowerSync could raise the charging current or restart the car while the Powerwall supplied the power. This happened most with generic chargers whose power reading drops to near zero when idle. Solar Surplus now counts the car's power only once.

## Solar Surplus can start charging when a Powerwall is holding back solar at its export limit

Tesla doesn't report when a Powerwall throttles solar at the site export limit. With a paired local gateway, PowerSync now detects this and turns on the new **Export Limit Clamped** sensor. On zero-export sites with a full battery, Solar Surplus can then start an idle car at its minimum current to use that solar. Without a fresh local gateway reading, the sensor is unavailable.

Update through HACS and restart Home Assistant.
