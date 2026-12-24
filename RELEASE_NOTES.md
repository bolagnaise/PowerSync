<!-- release: v2.12.2205 -->

## Fronius GEN24 battery hold works during EV charging

On Fronius GEN24 systems with a Reserva or BYD battery, the home battery could keep discharging while an EV was charging, even when PowerSync was set to hold it. With Fronius Modbus 1.4 and later, the inverter refused PowerSync's hold request and PowerSync returned the battery to Auto.

PowerSync now selects the inverter's **Block Discharging** mode. The battery stops supplying the home and car, and spare solar can still charge it. The same change applies to **Hold SoC** and to idle periods in Smart Optimization.

Update through HACS and restart Home Assistant.
