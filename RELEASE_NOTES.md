<!-- release: v2.12.1983 -->

## Boost no longer stopped seconds after it starts

Pressing Boost on a car that Smart Schedule was waiting to charge could start the car and then stop it again a few seconds later, with Smart Schedule showing "Waiting for …". Smart Schedule had decided to stop its own session just before Boost took over, and that stop was carried out after Boost had already started the car.

Smart Schedule, Price-Level and other automatic modes now check again, just before sending a stop, that they still control the car. If Boost (or another mode) has taken over in the meantime, the stop is not sent and Boost keeps charging.

## Boost and faster charging no longer refused as "Waiting for shared site charging headroom"

With Tesla rate management turned on for a car connected through a Tesla BLE bridge, Boost, or any increase in charging speed, was often refused as "Waiting for shared site charging headroom" even with plenty of spare import capacity. The bridge reports the car's charging every 10 to 20 seconds, and PowerSync only accepted a car reading taken within 5 seconds of the latest Powerwall meter reading.

When the car's reading is older than that, PowerSync now counts the full requested charging rate on top of what the meter shows, rather than refusing. Your import limit is still respected, so a Boost that would genuinely go over it is still refused.

Update through HACS and restart Home Assistant. No settings change is needed.
