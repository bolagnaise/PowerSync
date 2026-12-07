<!-- release: v2.12.2016 -->

## GoodWe no longer shows a car's charge level as the home battery

When PowerSync read a GoodWe battery through Home Assistant sensors, it could pick a battery sensor from another device, such as a car. The home battery then showed the wrong charge level, and battery control could stop working.

When PowerSync has to find the sensors itself, it now takes them from your GoodWe integration and won't mix devices. If it can't find a full set, it waits instead of guessing.

Update through HACS and restart Home Assistant.
