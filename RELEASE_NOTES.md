<!-- release: v2.12.2018 -->

## Powerwall: short exports start faster on Automatic

With **Preferred battery control** set to **Automatic**, planned exports with 15 minutes or less left can now use Local V1R, which responds in seconds. Before, they always used the slower Tariff method. Tariff is still used when Local V1R isn't suitable, including when the network export guard is on.

## Powerwall: quicker demand-window retries

Turning grid charging off for a demand window could be refused while PowerSync was saving other settings to the gateway. It now waits for that save and tries again within seconds, instead of a minute later.

Update through HACS and restart Home Assistant.
