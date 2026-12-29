<!-- release: v2.12.2249 -->

## Enter your exact daily supply charge in the dashboard

The Smart Optimization settings in the PowerSync dashboard only accepted a **Daily supply charge** with up to two decimals, so a charge such as 0.6745 was refused. The dashboard now accepts the exact amount, as Home Assistant's Configure form already did.

**Cost Neutral daily target** had the same limit and now accepts up to four decimals.

Update through HACS, restart Home Assistant, then refresh the dashboard page.
