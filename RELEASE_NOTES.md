<!-- release: v2.12.1981 -->

## Tesla Automatic control: home load no longer comes out of the export

In Automatic control, a forced export on Local V1R held the battery to **Maximum discharge power**, so your home load came out of the export. With the default 5 kW and a 5 kW export limit, about 0.5 kW of home load meant only about 4.5 kW reached the grid. Tariff control exported the full limit while the battery also powered the home.

Automatic now exports through Tariff when Maximum discharge power is too low to cover both your gateway's export limit and the current home load, so export stays at the limit as it did with Tariff. Short Local V1R export windows in Automatic can also draw more than Maximum discharge power to cover the home, up to 10 kW or your gateway's own limit. Local V1R and fixed battery-output targets still treat Maximum discharge power as a hard limit.

Update through HACS and restart Home Assistant. If you raised Maximum discharge power only to work around this, you can set it back.
