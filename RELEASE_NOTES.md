<!-- release: v2.12.2104 -->

## Cloud dispatch test: second variant for Powerwall firmware 27.2.0

**Test Powerwall cloud dispatch** now sends its battery request in the same message format other cloud services use, without PowerSync's local delivery-channel marker. On 27.2.0 the earlier format was refused with "operation 1770 not granted", both locally and through Tesla's cloud. If you're on 27.2.0, run the action again from Developer tools → Actions and post the result in Discord. To repeat the old format, set **Envelope delivery channel** to `hermes`. Set **Route** to `local` to send the same message straight to the gateway over your network instead.

Update through HACS and restart Home Assistant.
