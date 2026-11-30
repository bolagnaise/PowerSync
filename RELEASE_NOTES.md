<!-- release: v2.12.1911 -->

## Boost works again after an unconfirmed start on a car the cloud cannot reach

If a Boost start could not be confirmed and the car was offline to Tesla's servers, PowerSync could keep that Boost waiting for confirmation indefinitely. Every later Boost for the car was then refused with "Previous Boost start recovery remains pending". PowerSync now also accepts the car's own Bluetooth bridge reporting it stopped (0 kW, timestamped after the Boost), so the earlier Boost clears by itself.

Update through HACS and restart Home Assistant.
