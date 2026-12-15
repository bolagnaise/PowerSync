<!-- release: v2.12.2117 -->

## A failed AEMO spike restore no longer blocks your Powerwall

If Tesla kept refusing PowerSync's attempt to put your normal tariff back after an AEMO price spike, PowerSync held control of the Powerwall until it succeeded, so your automations and other battery controls could not run in the meantime.

After 15 minutes of failed attempts, PowerSync now leaves the Powerwall in Self-Powered, hands control back, and keeps retrying the restore every 10 minutes. If you or an automation change the operation mode in the meantime, the retry keeps your choice. If your normal tariff is already live at Tesla, PowerSync no longer uploads it again.

Update through HACS and restart Home Assistant.
