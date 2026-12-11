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
