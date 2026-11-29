<!-- release: v2.12.1889 -->

## EV charging works with EPEX price sensors in SEK and other currencies

If you use EPEX Day-Ahead with your own import price sensor in SEK/kWh (or another non-euro currency), the home battery optimizer used those prices, but EV charging did not. Smart Schedule, Scheduled Charging and Price Level all treated the price as unknown, so the car never started charging.

EV charging now reads the same sensor in its own currency. Limits entered in öre/kWh (or ct/kWh) compare against it directly. Update through HACS and restart Home Assistant.

## Smart Schedule is simpler and learns from your trips

Smart Schedule now asks two things first: whether to learn departure times and target from your trips, and where to charge from (Cheapest, Solar + home battery only, or Solar only). Target, departure times and the detailed battery and grid controls are under Advanced.

PowerSync suggests departure times and a target SOC from each car's recorded trips. It also warns when Limit grid import and Stop at battery floor make the target unreachable. Learning is on by default only for cars new to Smart Schedule. Existing cars keep their saved settings until you turn it on or press Apply suggestions. Update through HACS and restart Home Assistant.
