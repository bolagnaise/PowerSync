<!-- release: v2.12.2258 -->

## Tesla: fewer repeat commands during an optimiser export

During an optimiser-run force discharge, PowerSync could re-send the operating mode, tariff and reserve to Tesla even though the settings already there still covered the export. This happened when the planned end time moved by only a few seconds, and it showed up as extra entries in the Tesla app's **Settings Changes** history.

PowerSync now adjusts only its own stop time for those small changes. It still re-sends the settings when the export needs a longer tariff window, or when it has to end noticeably earlier to protect your reserve.

This applies to Tesla Powerwall force discharges started by the optimiser. Update through HACS and restart Home Assistant. There are no settings to change.
