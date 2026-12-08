<!-- release: v2.12.2029 -->

## Force Charge and Force Discharge no longer show a false error

Running **PowerSync: Force Charge** or **PowerSync: Force Discharge** from Developer tools could show "expected a dictionary, but got NoneType" on non-Tesla batteries, even when the command worked. Home Assistant now shows whether it succeeded.

## Fewer Sungrow commands while export is blocked

While solar export was blocked, PowerSync kept sending the same operating mode to Sungrow inverters. It no longer repeats that command just because export is blocked.

Update through HACS and restart Home Assistant.
