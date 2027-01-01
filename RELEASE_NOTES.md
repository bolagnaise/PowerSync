<!-- release: v2.12.2268 -->

## Smart Optimization: morning exports are no longer held back by the next evening

This affects sites with Auto-apply optimizer reserve turned on that export from the battery after midnight.

Auto-apply adds the energy your home needs until the next charge to your Minimum discharge level. After midnight, it also counted the coming evening's exports, so the floor kept a whole night of home use in reserve. The battery could still be well above your minimum when solar took over in the morning.

Overnight and morning exports now only leave enough for your home until the battery next charges. The evening allowance applies once those exports have finished. Your Minimum discharge level and hardware backup reserve are unchanged.

Update through HACS and restart Home Assistant. This has been tested in software but not yet on a live system.
