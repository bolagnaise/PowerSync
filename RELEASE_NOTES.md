<!-- release: v2.12.2273 -->

## GoodWe: running the house from the grid at negative prices no longer stops between price updates

This affects GoodWe hybrids on Amber with the experimental option **Run the house from the grid when import is negative** turned on.

Each Amber price covers a fixed period. When one ended, PowerSync could take several minutes to fetch the next one. It treated the price as unknown in the meantime, so it switched the inverter back to normal and solar ran the house again, even though import was still negative.

PowerSync now fetches the next price as soon as the current one ends, and keeps the grid supplying the house for up to two minutes while it waits. It still returns to normal as soon as it sees a price of 0c or above, or if no new price arrives in that time.

Update through HACS and restart Home Assistant. You don't need to change any settings. This has been tested in software but not yet on a real GoodWe.
