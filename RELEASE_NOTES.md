<!-- release: v2.12.2166 -->

## Tesla cars stay on their BLE bridge

This finishes the BLE-first work from v2.12.2165. With a BLE bridge mapped to a Tesla, these paths no longer drift to Teslemetry or Tesla Fleet while the bridge is connected:

- The background charge-limit sync never writes through the cloud. If the car is asleep, the sync waits for the next BLE reading. This was the write that moved a car onto the Teslemetry route in the first place.
- A charging session that started on the cloud route returns to BLE as soon as the bridge has a fresh reading, or when the cloud provider runs out of command credits.
- Stop goes over BLE when the cloud provider is out of credits. An old cloud reading that says "not charging" can no longer skip a Stop while the bridge is connected.
- Recovery wakes and the daily capability refresh wake the car over BLE first.
- A recovery read no longer makes a paid Teslemetry refresh while the bridge is connected.

## Fewer Teslemetry credits used

Reading a Tesla's in-car charging schedule now uses Home Assistant's Tesla Fleet integration first when the car is in both Tesla Fleet and Teslemetry. Before, it made a live Teslemetry read every 15 minutes for each awake car, which could use up a monthly credit allowance on its own.

## Charge on Solar no longer uses PowerSync Fleet

Tesla's native Charge on Solar setting is now sent through the BLE bridge, or Teslemetry when there is no bridge. PowerSync's own Tesla Fleet connection is used for the battery only and never sends anything to a car.

Update through HACS and restart Home Assistant.
