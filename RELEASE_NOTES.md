<!-- release: v2.12.2138 -->

## Solar curtailment card no longer shows a stale status in Amber Smart Shift mode

After switching the battery control method from Tesla to Amber Smart Shift, the dashboard could still show a Solar curtailment card with "Curtailment requested". PowerSync does not curtail solar in Amber Smart Shift mode, so that status came from the last Tesla setting PowerSync had saved, not from a new command.

In Amber Smart Shift mode PowerSync no longer reports solar curtailment, and the card is hidden. Your Tesla Powerwall sensors stay available. Update through HACS and restart Home Assistant.
