<!-- release: v2.12.2186 -->

## Scheduled Charging leaves a finished Tesla Bluetooth car alone

When a car connected only through Tesla Bluetooth reached its charge limit, Scheduled Charging could keep trying to start it for the rest of the window. Each try could wake the car. With **Keep home battery for the house** on, it could also switch the home battery hold on and off.

Scheduled Charging now leaves the car alone after it reports that charging is complete, for as long as the Bluetooth connection stays up. If the connection drops and returns, PowerSync may check the car once more, but repeated checks no longer switch the battery hold on and off.

If you raise the car's charge limit during the window, Scheduled Charging can start it again once the car stops reporting complete.

Update through HACS and restart Home Assistant.
