<!-- release: v2.12.2193 -->

## Scheduled Charging takes over from Solar Surplus without stopping your Tesla

When a Scheduled window opened while Solar Surplus was controlling a Tesla, PowerSync sent the car a Stop before the Start. If the car or its Bluetooth bridge didn't confirm that Stop, PowerSync could refuse the Start and leave the car not charging. This was most likely when the car's own schedule began at the same time.

Now, when Scheduled takes over from Solar Surplus:

- A car that is already charging keeps charging, and Scheduled sets its charge rate.
- A car Solar Surplus wasn't charging gets only the Start.

If an earlier command to the car is still unconfirmed, PowerSync sends Stop first, as before.

## Car names on the Home Assistant EV panel

Bluetooth cars now show a short name, such as **Comet** instead of **Tesla BLE (comet_ble)**. The name comes from the Bluetooth prefix, and names you chose yourself don't change.

Update through HACS and restart Home Assistant, then refresh your browser.
