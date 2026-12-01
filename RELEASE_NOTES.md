<!-- release: v2.12.1931 -->

## Boost no longer blocked by a charge limit the car already has

When Boost (or any charging action) set a Tesla's charge limit over Bluetooth to the value the car already had, for example 80% on a car already at 80%, PowerSync could not confirm the write because the bridge never reports an unchanged value. It then held every Bluetooth charging command for that car, so the Boost start never reached it. PowerSync now confirms the limit from the bridge's next reply after the write, and an earlier unconfirmed limit write clears on its own the same way.

## Recovering one car's Bluetooth bridge no longer depends on the other car

With two Teslas on Bluetooth bridges, **Recover held BLE charging commands** for one car could be aborted with `recovery_scope_changed` by the other car's normal charging commands, and the aborted recovery could leave the bridge locked. Each configured bridge is now recovered on its own: the other car's history stays held and its commands neither wait for nor interrupt the recovery.

Update through HACS and restart Home Assistant.
