<!-- release: v2.12.2164 -->

## Tesla forced exports no longer re-send settings every five minutes

During an optimizer forced export, PowerSync uploads a temporary Tesla tariff that already covers the whole export window. When the planned finish time moved a few minutes later, PowerSync re-sent the grid setting, operation mode, tariff and backup reserve at every five-minute check, even though the uploaded tariff still covered the new finish time. These writes showed up in the Tesla app's change history.

PowerSync now just moves its own finish time while the uploaded tariff still covers it. It re-sends the Tesla settings only when the export needs to run past that tariff, when the tariff is about to end, when the export must stop earlier to protect your reserve, or when a previous stop did not finish. Update through HACS and restart Home Assistant.
