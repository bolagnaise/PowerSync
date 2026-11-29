<!-- release: v2.12.1881 -->

## EV charging settings are grouped by charger

The **EV charging** settings screen now shows only the Tesla controls at the top. Each charger type (Tesla BLE (ESPHome) bridge, OCPP, Zaptec, generic charger and Sigenergy) sits in its own collapsible section, which opens when that charger is enabled or one of its fields needs attention. Entity fields use Home Assistant's entity picker, and the old OCPP WebSocket port only appears if you had changed it. Your saved settings carry over unchanged.

## Tesla control method help covers Teslemetry Bluetooth

The help under **Tesla control method** now explains all four choices. If you use the Teslemetry Bluetooth integration in Home Assistant, choose **Teslemetry Bluetooth** (or **Both** if the car also has a Teslemetry or Tesla Fleet integration). The **Tesla BLE entity prefix** is only for ESPHome bridges.

## Clearer settings screens

- Initial Smart Optimization setup uses the same collapsible groups as the existing-install settings, with Core goals open.
- Amber export price boost and chip mode settings are in their own sections.
- The settings menu lists pricing, optimization and EV settings first; **Display currency** moved to **Advanced settings**.
- Screens, fields, errors and menu entries that showed raw names now have proper text, including the SolarEdge connection screen, the GloBird portal login and several battery connection errors.

Update through HACS and restart Home Assistant.
