<!-- release: v2.12.2005 -->

## GoodWe battery holds now work over Direct IP

On compatible GoodWe inverters, PowerSync now keeps the battery from powering the house during planned holds and when you use **Hold SoC**. Spare solar can still charge the battery. When the hold ends, PowerSync checks that the inverter has returned to normal self-consumption and retries if the change isn't confirmed.

This works with **EMS control method** set to **Direct IP control** on inverters that support GoodWe's EMS controls. Update through HACS and restart Home Assistant.
