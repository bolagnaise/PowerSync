<!-- release: v2.12.1893 -->

## Read the Powerwall command journal while Tesla is unavailable

In Home Assistant, go to **Developer tools → Actions → PowerSync: Read Powerwall command journal**, choose the PowerSync entry for your site, and run the action. An administrator can copy the site's operations, submitted tasks, effects with uncertain outcomes, and restoration obligations. Reading the journal uses local memory and sends no commands to the battery.

Previously a Tesla authentication failure hid the journal behind a generic HTTP 500 settings error. The settings response now identifies the upstream HTTP status and points to the local action.

Update through HACS and restart Home Assistant to enable the action. If you are investigating an incident on an older version and still need its live journal, capture it before upgrading. A Core restart clears that in-memory history.
