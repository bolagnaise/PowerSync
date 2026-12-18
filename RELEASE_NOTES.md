<!-- release: v2.12.2141 -->

## Smart Schedule no longer buys paid grid power days before departure

With Charge from set to Cheapest and a departure set, a car that needed slightly more energy than the free or cheapest windows could supply started charging straight away at the highest allowed price, even days before departure. It then often stopped again a few minutes later. On a Tesla Powerwall site the battery could supply that charging.

PowerSync now schedules that paid top-up in the last hours before departure. The cheaper windows run first, and the paid power is only used if they really fall short. Cars without a departure are unchanged. Update through HACS and restart Home Assistant.
