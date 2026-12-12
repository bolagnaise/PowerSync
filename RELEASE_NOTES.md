<!-- release: v2.12.2086 -->
## Localvolts: fix "returned no prices for this NMI"

Since v2.12.2083 some Localvolts setups got no prices, and setup showed "Localvolts accepted the API key but returned no prices for this NMI". This release fixes it:

- If Localvolts doesn't answer the 24-hour forecast request, PowerSync falls back to the simpler request used before v2.12.2083, so live prices keep flowing.
- Prices for a single meter are always used, even when Localvolts labels the meter slightly differently from how the NMI was entered (for example with the extra checksum digit).

Update through HACS and restart Home Assistant. If Localvolts still shows as unavailable, reload the integration.
