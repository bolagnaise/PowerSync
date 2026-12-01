<!-- release: v2.12.1917 -->

## Dynamic EV stops retrying a Tesla that has finished charging

When a Tesla connected through an ESPHome Bluetooth bridge finished charging at its own charge limit, Dynamic EV could keep trying to change its charging current every few minutes until the charging session ended. With the EV provider set to **Both**, each failed Bluetooth attempt then fell back to the Tesla Fleet API, which can wake the car and add Fleet API cost. PowerSync now sends no charging commands while the car's bridge is connected, reports **Complete**, and no charging power is measured. Normal control resumes as soon as the car reports anything else, for example after you raise its charge limit.

## Tesla battery level from a mapped Bluetooth bridge

With the EV provider set to **Both** and cars mapped to their Bluetooth bridges, Price Level charging and Dynamic EV could log "Could not find EV battery level" even though the mapped bridge's battery sensor had a value. PowerSync now reads the battery level from the bridge mapped to that car while the bridge is connected to it. Dynamic EV also reads the **Battery** sensor of Bluetooth-only cars.

Update through HACS and restart Home Assistant.
