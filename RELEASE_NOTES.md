<!-- release: v2.12.1950 -->

## Scheduled Charging can stop a Tesla again after you change its BLE vehicle mapping

After you changed the EV provider, BLE prefix or VIN-to-bridge mapping, Scheduled Charging could no longer stop the car. This hit the Stop at the end of the window and the Stop for a car that started charging on its own outside the window. Each attempt logged `Could not find Tesla charge switch entity (switch.*charge)`, and no Stop reached the car. While that Stop was failing, the **Keep home battery for the house** hold could also stay on for up to 15 minutes after the window ended.

A Stop now releases the old BLE route and goes through the car's current bridge. As before, this happens only when the same bridge is still installed and no earlier command is unconfirmed.

Update through HACS and restart Home Assistant.
