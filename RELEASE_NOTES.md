<!-- release: v2.12.2212 -->

## Bluetooth-controlled Teslas with their own schedule are no longer planned twice

If PowerSync controls your Tesla over Bluetooth only (Tesla BLE provider) and the car also has its own charging schedule in the Tesla app, the optimizer could count the car's charging twice. It then planned for less room under your grid import limit than you really had, so it could hold the home battery idle or charge it more slowly while the car was due to charge.

PowerSync now uses your Tesla VIN to BLE bridge mapping to recognise that both belong to the same car, and plans its charging once.

This applies to homes using the Tesla BLE provider with a VIN mapping, where Home Assistant's Tesla Fleet or Teslemetry integration can also see the car's schedule. Update through HACS and restart Home Assistant.
