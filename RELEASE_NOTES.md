<!-- release: v2.12.1894 -->
## GoodWe battery mode control recovers after a failed check

After PowerSync changes the GoodWe operation mode, it reads the mode back to check it. If the inverter briefly rejected that check (often while Home Assistant was starting), every later battery mode change failed with `Unknown setting "work_mode"` until the integration was reloaded. Self-consumption restore and the battery hold during EV charging were affected. A rejected check no longer blocks later mode changes.

## EV charging plans respect the phase load management safety margin

When phase-aware EV load management is enabled, the car is limited to your mains limit minus the safety margin. Charging plans now use the same lower limit when the home battery charges at the same time, so the plan doesn't count energy the car can't actually get.
