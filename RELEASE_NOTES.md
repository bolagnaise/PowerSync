<!-- release: v2.12.1907 -->

## Tesla Boost and timed Start work after changing the control method

After you switched your Tesla control method (for example from Both back to Fleet API only), v2.12.1905 let automatic charging release the old Fleet API or Teslemetry connection, but Boost and a timed Start from the dashboard or app still could not. Start was refused with "Tesla finite EV producer binding changed before dispatch", and Boost kept waiting for Tesla command recovery without waking the car or sending anything.

Boost and timed Starts now release the old connection before they begin, as long as the same vehicle entities are still installed and no earlier command, Boost or timed charge is still waiting to finish. They then follow the normal Fleet API start, which wakes the car when needed.

## Home-battery EV charging finishes at your departure time

With **Solar + home battery** and a departure time set, the plan charged the car from the home battery as early as possible, for example from 20:36 for a 05:00 departure. It now plans those hours to finish just before the departure, keeping the home battery available until then. With **Use grid after the floor**, the battery still goes first so grid charging can follow. Without a departure time, the car still charges as soon as it can.

## Tesla Bluetooth charging no longer held by an unconfirmed charge-limit change

If a charge-limit change sent through the ESPHome Tesla BLE bridge was never confirmed, PowerSync could block every Bluetooth charging command for that car, in one case for more than a day, so planned charging did not happen. PowerSync now clears that hold once the same bridge reports a charge-limit reading received after the change. **Recover BLE command history** also no longer refuses because another car has Fleet API commands on record.

## Free-grid hours show up in the car plan when the home battery is full

When the optimiser planned to refill the home battery during a free period, Smart Schedule assumed the battery used the whole site import limit for that period, even after the battery would be full. A car on **Cheapest** with a 0c price limit could then show no planned charging at all, for example on a 10 am to 2 pm free window. The plan now gives the car the hours after the home battery is full.

Update through HACS and restart Home Assistant.
