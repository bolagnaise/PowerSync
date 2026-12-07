<!-- release: v2.12.2009 -->

## Teslas away from home are left alone, whatever their location entity is called

If a Tesla's location entity didn't have the car's name in its ID (for example `device_tracker.location`), PowerSync couldn't see that the car was away. Smart Schedule could then stop it charging somewhere else. PowerSync now recognises these location entities and leaves the car alone while Home Assistant shows it as away.

Update through HACS and restart Home Assistant.
