<!-- release: v2.12.2072 -->

## Tesla: normal tariff comes back after a force charge

After a force charge or discharge, PowerSync puts your normal Tesla tariff back. For some sites Tesla rejected that tariff with "Invalid tariff provided", so the gateway stayed on the force tariff and Smart Optimization paused until the cleanup finished. Tesla leaves out zero values when it sends a tariff back, and PowerSync rebuilt the 00:00–00:30 slot as 00:00–24:30. That slot is now rebuilt as 00:00–00:30.

If you moved from a dynamic-price provider such as Amber to a fixed-tariff provider such as AGL or a custom tariff, PowerSync could also restore an old price snapshot from the previous provider. It now restores your configured tariff instead.

A restore that was stuck finishes on its own once you update. Update through HACS and restart Home Assistant.
