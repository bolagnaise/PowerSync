<!-- release: v2.12.1998 -->

## Block battery export

The optimizer settings on the PowerSync dashboard now have a **Block battery export** switch next to **Allow grid charging**. While it is on, PowerSync will not export stored battery energy to the grid. That includes planned exports, exports already running, Amber SmartShift automatic discharge and AEMO spike mode. The battery still powers your home and solar can still export. Unlike **Power the home**, it stays on until you turn it off. A manual force discharge you start yourself still runs. Update through HACS and restart Home Assistant.
