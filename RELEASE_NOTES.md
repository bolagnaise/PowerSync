<!-- release: v2.12.2234 -->

## Powerwall cloud control now works through Teslemetry

If PowerSync connects to your Powerwall through Teslemetry, commands sent through the cloud were in a format Teslemetry refused. PowerSync now sends the format Teslemetry expects.

This affects:

- Force charge and discharge on Powerwall firmware 27.2 and later. Tesla blocked local control in that firmware, so PowerSync sends these commands through the cloud. This is for Smart Optimization subscribers only, because of Tesla's firmware changes.
- Going off-grid and reconnecting.
- Battery health and solar string readings taken through the cloud.

You don't need to pair anything again. If your Teslemetry account runs out of credits, PowerSync goes back to Tariff control.

## Easier Powerwall pairing with Teslemetry

After you pair a Powerwall through Teslemetry, PowerSync now looks up the gateway's address on your home network and saves it, if you haven't entered one and Home Assistant can reach it. An address you entered yourself is never changed.

Homes connected through PowerSync.cc or Tesla Fleet are unchanged. Update through HACS and restart Home Assistant.
