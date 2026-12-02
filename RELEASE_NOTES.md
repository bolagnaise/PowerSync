<!-- release: v2.12.1934 -->

## FoxESS PQ1 support

PowerSync now supports the FoxESS PQ1 single-phase stackable all-in-one, also sold as PowerQ or Power Cube (model labels such as PQ1-10.0), over Modbus TCP or RS485. Setup recognises the PQ1 by its model name. Before this, a PQ1 could be detected as an H3 Smart and read grid power from the wrong registers. An existing setup where a PQ1 was saved as another FoxESS model switches to the PQ1 map automatically. Reconfigure the FoxESS connection to save the PQ1 model.

PowerSync reads SOC, battery, grid and PV1–PV4 power, state of health and daily battery energy. It controls the PQ1 only through the inverter's remote power control:

- Force charge, force discharge and solar curtailment.
- IDLE, which holds the battery at 0 W. The battery neither charges nor discharges during the hold, and PowerSync renews it while it runs. If Home Assistant stops, or Monitoring Mode is turned on, the inverter returns to its own mode within about 10 minutes.

When control ends, PowerSync turns remote control off and restores the inverter's previous remote-control target. Work mode, minimum SOC and charge/discharge current limits are shown read-only because the PQ1 does not apply local changes to them; set those in the FoxESS app. Profit Max solar-export charge holds are not available on the PQ1 for the same reason.

PQ1 support is based on register data captured from a PQ1-8.0. On first use, check that SOC, battery power and grid import/export match the FoxESS app, then watch one force charge and one force discharge. The FoxESS Cloud API connection also works with the PQ1.

H3-Pro and H3 Smart solar string readings now show a small negative idle value as 0 instead of a very large number.

Update through HACS and restart Home Assistant.
