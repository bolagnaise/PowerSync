<!-- release: v2.12.2131 -->

## Powerwall exports no longer refused on slow gateways after the export limit is set

On some Powerwall gateways each local reading takes 3–5 seconds. When PowerSync started a battery export, it set the temporary export limit and then read it back. By the time that readback finished, the earlier check that Tesla's cloud allows battery export had expired. PowerSync then refused its own export with "native_export_rule_invalid", cancelled it and tried again every minute without ever exporting.

PowerSync now checks Tesla's export permission again while it reads back the export limit, so both checks are current together. If Tesla says export isn't allowed, or doesn't answer, PowerSync still holds off. Update through HACS and restart Home Assistant.
