<!-- release: v2.12.1923 -->

## Smart Schedule waits for your departure when charging from the home battery

With **Charge from: solar + home battery**, **grid after the floor** turned on and a departure time set, Smart Schedule started emptying the home battery into the car as soon as you plugged in, even when departure was hours away. It now uses the home battery as late as it can, so the car is ready just before you leave. If the battery can't cover the whole charge, it leaves time afterwards for grid charging at your price cap. If the cheap grid periods would be missed that way, it keeps the earlier battery-first plan.

## Tesla BLE: an unplugged car no longer blocks charging

If a BLE start or stop command couldn't be confirmed (for example, a start sent while the Wall Connector wasn't supplying power), PowerSync held all charging commands for that car until a Tesla cloud update arrived. An asleep or unplugged car never sends one. PowerSync now also accepts the car's own BLE bridge reading as confirmation once the command has had time to settle: Disconnected, Stopped or Complete. A stop also accepts No Power. A start does not, because it could still begin when power returns. The automatic recovery check now also starts reliably when Home Assistant starts.

Update through HACS and restart Home Assistant.
