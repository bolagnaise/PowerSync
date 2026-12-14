<!-- release: v2.12.2102 -->

## Test whether Tesla's cloud still accepts Powerwall battery commands on firmware 27.2.0

Powerwall firmware 27.2.0 refuses PowerSync's local battery commands with "operation 1770 not granted". There are reports that the same command still works when it goes through Tesla's cloud. This release adds a one-minute diagnostic, **Test Powerwall cloud dispatch** (`power_sync.powerwall_test_cloud_dispatch`), so owners with a paired gateway can check this on their own Powerwall.

It sends one short battery request (2 kW charge for 60 seconds by default) through Tesla's cloud, measures what the battery actually does, then hands control straight back to the Powerwall. Run it from Developer tools → Actions and press **Perform action**. The response says `obeyed`, `not_obeyed`, `refused` or `unknown`. It doesn't change your operation mode, tariff or PowerSync settings, and automations can't run it.

Update through HACS and restart Home Assistant.
