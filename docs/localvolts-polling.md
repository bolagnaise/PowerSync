# Localvolts price polling

PowerSync checks for new Localvolts import and export prices ten seconds after
each five-minute market boundary. If either price is missing, it retries every
ten seconds through three minutes after the boundary, then waits for the next
boundary. Other features may also request a refresh independently.

The previous complete pair may be retained for up to 60 seconds after its
interval ends while new prices are pending. After that, current prices are
cleared, the price sensors no longer restore an old value, and tariff sync
does not proceed without current prices. New complete prices restore normal
operation. Missing forecast prices are omitted rather than treated as zero;
a genuine price of zero remains valid.

Each request asks Localvolts for the interval in progress through the next 24
hours, so the optimizer plans against Localvolts' own forecast. A response
that is an error message, or rows for a different NMI, are not used as prices.
When a new interval's prices arrive, the optimizer re-plans straight away
rather than waiting for the next five-minute boundary, so a wholesale spike is
acted on in the interval it happens.

## Peer-to-peer (P2P) share

Once each interval's prices arrive, PowerSync also reads Localvolts' per-circuit
figures for that interval and shows them as two sensors:
`sensor.power_sync_localvolts_p2p_export_share` and
`sensor.power_sync_localvolts_p2p_import_share`. Each shows the percentage of
that interval's export or import matched with peers. Its attributes give the
matched rate in c/kWh, the matched cost, the volume and the interval end. If
Localvolts doesn't report P2P figures for an interval, the sensors show unknown.
P2P figures never affect prices.

The optimizer keeps valuing exports at Localvolts' `earningsFlexUp`. That is
what one more exported kWh earns in the interval, whether it is matched with a
peer or sold on the spot market. Peer matches are set against estimated
volumes, so the matched share or rate is not added on top. Adding it would
count the same earnings twice.
