<!-- release: v2.12.1889 -->

## EV charging works with EPEX price sensors in SEK and other currencies

If you use EPEX Day-Ahead with your own import price sensor in SEK/kWh (or another non-euro currency), the home battery optimizer used those prices, but EV charging did not. Smart Schedule, Scheduled Charging and Price Level all treated the price as unknown, so the car never started charging.

EV charging now reads the same sensor in its own currency. Limits entered in öre/kWh (or ct/kWh) compare against it directly. Update through HACS and restart Home Assistant.
