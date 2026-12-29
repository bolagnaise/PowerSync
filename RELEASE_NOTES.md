<!-- release: v2.12.2251 -->

## Clearer Hardware backup reserve setting

The description of **Hardware backup reserve** now says to set it to match the backup reserve currently set in your battery manufacturer's app. Saving it in PowerSync does not change the battery's own setting.

To make your battery stop powering the house at a different level, change the reserve in the manufacturer's app first, then enter the same value in PowerSync. PowerSync uses this value when it restores the reserve after temporary hold or force-control modes.

This changes the wording only; battery control works as before. Update through HACS and restart Home Assistant.
