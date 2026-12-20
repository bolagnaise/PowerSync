<!-- release: v2.12.2159 -->

## Localvolts prices now use API version 2

PowerSync now reads Localvolts prices from version 2 of the Localvolts API, which Localvolts recommend. If version 2 can't give a full import and export price, PowerSync falls back to version 1 automatically, so your prices keep coming either way. You don't need to change any settings.

The peer-to-peer matched rate shown on the Localvolts P2P sensors was 100 times too high. It now shows the correct c/kWh.

Update through HACS and restart Home Assistant.
