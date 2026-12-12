<!-- release: v2.12.2085 -->

## Debug log: plan-check details now include EV charging and prices

When the optimizer's plan check fails ("Optimizer command-mode projection failed on pass N"), the debug log line added in v2.12.2079 now also records the EV charging plan, prices and the other per-slot settings that check used. With a car plugged in, the earlier line wasn't enough for support to rebuild the failed check. Battery and EV control are unchanged. Update through HACS and restart Home Assistant.
