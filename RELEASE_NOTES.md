<!-- release: v2.12.2182 -->

## Restarts no longer use up your Solcast allowance

If you entered a Solcast API key in PowerSync, every Home Assistant restart or PowerSync reload requested a new forecast straight away. Combined with the normal refreshes, a few restarts could use all 10 of Solcast's daily requests and show "Solcast API daily limit reached" in the log.

PowerSync now keeps using the forecast it already saved that day and fetches the next one when it was originally due. Changing your API key, rooftop sites or estimate type still fetches a new forecast. The log message also now says when the allowance resets (00:00 UTC).

The first restart after this update still makes one request. Update through HACS and restart Home Assistant.
