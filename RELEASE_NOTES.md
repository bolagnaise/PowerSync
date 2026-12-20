<!-- release: v2.12.2156 -->

## Sungrow forced charge no longer blocked by a leftover 0.01 kW charge limit

If an earlier battery hold left the Sungrow "Max. charging power" setting at 0.01 kW (for example after a restart lost the original value), every later forced charge was accepted but the battery drew almost nothing from the grid.

Before a forced charge, PowerSync now checks that setting. If it is still at the 0.01 kW hold value, PowerSync sets it back to your configured maximum charge rate. Update through HACS and restart Home Assistant. If your Max. discharging power is also stuck at 0.01 kW, set it back in iSolarCloud.
