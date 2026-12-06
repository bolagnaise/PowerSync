<!-- release: v2.12.2002 -->

## GoodWe: planned battery holds now keep the charge

When the optimizer planned to hold the battery for more expensive hours, GoodWe batteries kept powering the house and could be empty before the evening peak. With **EMS control method** set to Home Assistant entity control, PowerSync now stops the battery discharging during these holds. Spare solar can still charge it.

GoodWe systems using Direct IP control still can't hold the battery. If you have the GoodWe Experimental integration, you can switch to entity control in PowerSync's GoodWe settings.

## EPEX day-ahead: published prices count in full

The optimizer treated prices more than a few hours ahead as uncertain, even when they were already fixed in the day-ahead market. This could make it use stored energy too early or skip cheap overnight charging. Published day-ahead prices now count in full. Predicted prices beyond the published days are still treated with caution.

Update through HACS and restart Home Assistant.
