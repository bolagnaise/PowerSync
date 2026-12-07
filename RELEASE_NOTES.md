<!-- release: v2.12.2021 -->

## Teslas keep charging when Price Level and Solar Surplus swap control

With both modes on, each time the price crossed your limit the car was stopped and then started again. Now a charging Tesla keeps charging while control passes between them.

- **Price goes above your limit:** Solar Surplus takes over if there's enough spare solar. Otherwise Price Level stops the car.
- **Price drops back:** Price Level takes over again without stopping the car.

## A bouncing price no longer keeps restarting your Tesla

After Price Level stops the car because of the price, it waits until the price has stayed within your limit for 10 minutes before starting again. Free or negative prices start straight away, and so does a price drop after more than 30 minutes above your limit.

Update through HACS and restart Home Assistant.
