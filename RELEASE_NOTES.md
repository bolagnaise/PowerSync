<!-- release: v2.12.2183 -->

## Tesla Electric's Dynamic Plan (Australia)

You can now choose **Tesla Electric — Dynamic Plan** as your electricity provider. Pick your electricity network and PowerSync fills in the peak, off-peak and midday rates from Tesla's published rate sheets. Check them against your plan in the Tesla app, because Tesla can change them. Energex owners enter their own rates, because no Energex sheet was available.

Exports are priced at 90% of AEMO's live five-minute price, and never below 0c. No API key is needed.

**Prices and monitoring only.** Tesla's plan terms rule out other optimisation programs for your Powerwall. PowerSync shows live prices, costs and its plan, but never controls the battery on this plan. Monitoring Mode stays on, and battery commands are refused, including manual ones. Restore Normal still works, so you can end a force charge or discharge that was already running.

This has not been tested on a live Tesla Electric account yet, so compare the costs with your first bill.

Update through HACS and restart Home Assistant.
