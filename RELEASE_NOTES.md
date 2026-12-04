<!-- release: v2.12.1975 -->

## GoodWe discharge no longer imports from the grid

For GoodWe inverters controlled through the GoodWe Home Assistant integration (EMS control method **Home Assistant entity control**), a PowerSync discharge or export fixed the battery's output at the requested power, and the grid covered the rest of the house load. For example, a 0.1 kW manual discharge could import almost 6 kW. PowerSync now uses GoodWe's export mode, so the battery covers the house first and then exports the requested amount, as the direct IP connection already did.

Update through HACS and restart Home Assistant. No settings change is needed.
