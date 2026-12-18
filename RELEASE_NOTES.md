<!-- release: v2.12.2136 -->

## SAJ H2 readings work when the "Fast" sensors are disabled

Recent SAJ H2 Modbus versions (3.1.3 and later) create their "Fast …" sensors disabled by default. PowerSync picked those Fast sensors over the regular ones even when they were disabled, so it could find no grid, battery, solar or load readings and could not control the battery on new SAJ setups.

PowerSync now skips disabled sensors and uses the regular SAJ sensors instead. If you enable the Fast sensors, it still uses them for fresher readings. Update through HACS and restart Home Assistant.
