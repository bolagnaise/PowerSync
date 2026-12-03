<!-- release: v2.12.1962 -->

## Battery plan counts the energy your car takes from the home battery overnight

When Smart Schedule planned a car to charge from the grid overnight, the battery plan assumed all of that charge came from the grid. Unless **Preserve Home Battery** is on, nothing stops the home battery powering the car, so it does, in self-consumption. The plan therefore treated energy the car was about to take as spare and could export it in the evening at the feed-in price. The battery then ran empty under the car overnight, and the house bought that energy back at the full import price. This affected every battery goal: Standard, Cost Neutral and Profit Max.

Now the plan counts the home battery as a source for the car in grid charging windows unless Preserve Home Battery is on, matching what the battery actually does. Evening battery exports only use energy the house and car won't need before the battery next charges. A car's **Keep home battery above** level and **Stop at battery floor** still apply. With Preserve Home Battery on, the car still charges from the grid only.

PowerSync also now logs a warning when a battery plan exports energy it expects to buy back later at a higher price, so a similar mismatch is easy to spot.

Update through HACS and restart Home Assistant.
