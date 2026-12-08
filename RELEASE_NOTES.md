<!-- release: v2.12.2040 -->

## Powerwall local control keeps working during a tariff update

A local charge or export could fail if it started while PowerSync was still checking a tariff update with Tesla. On sites with a gateway import or export limit, later commands could then keep failing until you changed the control method. Local commands no longer wait for that check, and PowerSync returns to local control if tariff control is refused.

## Unplugged Teslas release their reserved power sooner

With a paired Tesla BLE bridge, unplugging a fully charged car could trigger a new Scheduled charge, and the power reserved for it could stay reserved after the bridge showed it unplugged. PowerSync now skips that start, and releases the power once two bridge readings up to 15 minutes apart confirm the car has stopped or is unplugged. The bridge needs the charging freshness sensors for this.

Update through HACS and restart Home Assistant.
