<!-- release: v2.12.2150 -->

## Preserve home battery holds a Powerwall above 80% on Automatic again

With Preserve home battery on and Preferred battery control set to Automatic, a Powerwall above 80% could keep supplying the car during a Price-Level or scheduled charge. After one earlier local battery command had failed, PowerSync skipped the 0 W Powerwall hold without saying why and used the backup-reserve hold, which stops discharge only at 80%.

PowerSync now applies the 0 W hold in that case, including when Tesla's cloud relays local commands. When it still cannot apply the hold, the log now gives the reason. Update through HACS and restart Home Assistant.
