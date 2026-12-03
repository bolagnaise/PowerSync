<!-- release: v2.12.1965 -->

## EV charging at a price equal to your limit

Smart Schedule could skip grid charging when your tariff was exactly equal to the vehicle's maximum grid price. For example, a 6.6c rate with a 6.6c limit was treated as slightly over the limit, so Cheapest planned no grid charging for that period. Scheduled mode had the same check. A price equal to your limit now counts as allowed, as intended.

Update through HACS and restart Home Assistant.
