<!-- release: v2.12.1922 -->

## Clearing the Powerwall gateway IP now works

In **Configure → Tesla API connection**, emptying the Powerwall gateway IP address and pressing Submit kept the old address, so PowerSync went on polling the gateway over your local network. Clearing the field now removes the address and PowerSync switches to Tesla cloud data. Your Powerwall pairing is kept, so you can enter the address again later to resume local access.

Update through HACS and restart Home Assistant.
