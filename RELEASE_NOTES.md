<!-- release: v2.12.2026 -->

## Cars charge in free hours while the home battery fills

When the home battery was grid-charging in a cheap or free period, Smart Schedule could plan no car charging for the rest of that hour, even after the battery was full. It now gives the car the time the battery leaves free, so the plan shows charging as soon as there is room.

## Car charging no longer drops to the minimum after one spike

If grid import briefly went over your limit, PowerSync could keep cutting the car's charging rate, all the way down to its minimum, until a fresh reading arrived. It now makes one cut for one spike, and only cuts again if import is still over the limit.

## Tesla BLE bridge can be released after a restart

A companion bridge that started up held with no command history could not be released. It can now be released the same way as any other held bridge, and the recovery status shows the hold.

Update through HACS and restart Home Assistant.
