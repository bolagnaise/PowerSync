<!-- release: v2.12.2075 -->
## Advanced battery controls: fixed charge no longer refused by a small negative Home Load

A fixed-power charge, such as Charge to % at 4000 W, could be refused with "Fixed battery output requires coherent load and solar" when the Powerwall gateway briefly reported Home Load a few watts below zero, even with plenty of solar. A charge now treats that reading as zero home load, while site import, grid-charging and export limits are still enforced. Fixed discharge still refuses a negative Home Load reading. Update through HACS and restart Home Assistant.
