<!-- release: v2.12.1904 -->
## Tesla solar charging starts again after changing the BLE setup

If you changed your Tesla EV provider, BLE prefix or vehicle mapping (for example from BLE only to Both with a VIN mapping), Solar Surplus charging could stay stuck on "waiting for transport recovery and fresh vehicle confirmation" and never send a Start, even with the car awake and plenty of export. **Recover EV transport** could not clear it because there was nothing left to recover.

PowerSync now releases the old BLE route automatically when the same bridge is still installed and no earlier command is still unconfirmed. The next Start then uses your current setup. Nothing needs to be done after updating.

Update through HACS and restart Home Assistant.
