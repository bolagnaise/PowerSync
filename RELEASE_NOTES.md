<!-- release: v2.12.1959 -->
## Tesla BLE bridge from the PowerSync installer shows as connected

A Tesla BLE bridge flashed with the PowerSync browser installer could show **Disconnected** on the EV Charging card, with charging state Unknown, even while it was connected to the car and its commands worked. Its **BLE Status** entity always reads off on these bridges, and PowerSync relied on it. PowerSync now reads the bridge's connection from its **BLE disconnected time** sensor and turns that sensor on automatically if it is still off by default. A sensor you turned off yourself is left alone, and other bridge firmware is unchanged.

Update through HACS and restart Home Assistant. The bridge's connection is picked up within about 15 minutes of the restart.
