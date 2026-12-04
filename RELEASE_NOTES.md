<!-- release: v2.12.1973 -->

## Monitoring Mode always turns on

Turning on Monitoring Mode now always works. Before, if PowerSync couldn't confirm that it had put your battery back to its normal settings (for example when the Powerwall gateway wasn't answering on your network), it refused Monitoring Mode and carried on controlling the battery.

Now PowerSync stops controlling straight away. It still tries every route it has to put the battery back to normal: the local gateway, then the Tesla cloud. If that isn't confirmed yet, it keeps retrying in the background (after 1, 2, 5 and 10 minutes, then every 15 minutes) until the battery is back to normal or you turn Monitoring Mode off again. While a retry is pending, the Monitoring Mode switch shows a `restore_pending` attribute.

Update through HACS and restart Home Assistant.
