<!-- release: v2.12.2114 -->

## Tesla charging power shows correctly with Teslemetry

If you had Teslemetry's "DC charging power" sensor enabled, a Tesla charging at home could show as Charging at 0.00 kW in PowerSync. That sensor reads 0 kW during normal home (AC) charging, and PowerSync sometimes used it instead of the car's real charger power. The car's draw then appeared as house load rather than EV load.

PowerSync now ignores the DC-only sensor and reads the car's charger power, so the EV card, the EV power figures and Home Load show the real charging load again.

Update through HACS and restart Home Assistant.
