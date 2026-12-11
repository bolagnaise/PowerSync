<!-- release: v2.12.2081 -->
## Fewer PowerSync Cloud calls from Home Assistant

This update makes Home Assistant contact PowerSync Cloud less often, while keeping control the same.

- **Tesla live power through PowerSync Cloud** is now read every 30 seconds instead of every 15. Direct Tesla Fleet API and Teslemetry connections still refresh every 15 seconds. Sites with extra solar keep the 15-second refresh.
- **Tesla site settings** such as backup reserve and operation mode refresh every 5 minutes to pick up changes made in the Tesla app. Changes you make in PowerSync still show straight away.
- **Powerwall solar strings via Tesla's cloud** (used only when the local scan isn't fresh) refresh every 2 minutes instead of every 30 seconds, with one query instead of two.
- **Remote diagnostics access** polls every 15 seconds while idle instead of every 2 seconds. It speeds back up while a diagnostic session is active.

Update through HACS and restart Home Assistant.
