<!-- release: v2.12.2013 -->

## Your Tesla's battery size is filled in for you

PowerSync now works out your Tesla's battery size instead of assuming 60 kWh, so it better estimates how long charging will take to meet a departure time.

It works for cars connected through Tesla Fleet, Teslemetry or Tessie. Most cars get an estimate from their Tesla model and trim. Tessie also reports the energy in the battery, so PowerSync can measure the size. It makes no extra Tesla requests and never wakes the car.

If you've already entered a battery size, PowerSync keeps using it. The **EV Charging** dashboard shows the size in use and where it came from. Cars connected only by Bluetooth still need you to enter a size.

Update through HACS and restart Home Assistant.
