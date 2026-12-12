<!-- release: v2.12.2094 -->

## Fronius GEN24 battery controls work with Fronius Modbus 1.4

After updating the Fronius Modbus integration to 1.4 or later, PowerSync's force discharge, force charge, hold and restore commands failed with a write error and the battery did not change mode. That release renamed the storage mode options. PowerSync now uses the option names your installed Fronius Modbus version provides, so both older and newer versions work. Update through HACS and restart Home Assistant.
