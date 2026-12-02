<!-- release: v2.12.1945 -->

## Demand-window grid charging protection verifies on PowerSync Cloud sites

On Powerwall sites connected through PowerSync Cloud, turning grid charging off for a demand window could be reported as failed. This happened when PowerSync changed the backup reserve a moment later, as it often does on the hour and every five minutes. Tesla had accepted the change, but every follow-up check was refused, so the log filled with "did not verify" and "Failed to enforce demand grid-charging protection" errors through the afternoon. These checks now succeed when another PowerSync change happens at the same time.

If a check still fails, the warning now includes the reason for the last failed read.

## Fewer false errors when grid charging is turned back on

Tesla hides the grid charging setting while grid charging is allowed. When PowerSync turned grid charging back on (for example when the integration reloads), that hidden setting was logged as an error. It is now logged as a warning.

Update through HACS and restart Home Assistant.
