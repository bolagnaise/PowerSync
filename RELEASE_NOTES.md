<!-- release: v2.12.2125 -->
## Plan follows a manual discharge above your export limit

If you started a manual discharge at a power above your site export limit, the optimizer plan could not include it. The plan then showed the battery only covering the house, ending a discharge timer far above where the battery would actually finish. The battery itself still exported at the limit.

The plan now models a manual discharge at the rate your site can actually export, plus the house load, and shows the battery level falling until the timer ends or the battery reaches its floor. This affects the plan display and the plan after the timer ends; it does not change what the manual discharge sends to the battery. Update through HACS and restart Home Assistant.
