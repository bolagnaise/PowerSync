<!-- release: v2.12.2033 -->

## Faster solar charging over Tesla BLE

Cars controlled over a Tesla BLE bridge now follow solar every 10 seconds, up and down. Cars controlled over the Tesla Fleet API stay at 30 seconds, so they use no more API credits. Homes with two BLE bridges were stuck on the 30-second timer. That is fixed.

Solar charging now works out each car's power from the amps it reports over BLE. The car's own power reading is in whole kilowatts, so it hid up to 1 kW and made the charge rate swing. Update through HACS and restart Home Assistant.
