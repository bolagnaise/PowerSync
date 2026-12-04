<!-- release: v2.12.1978 -->

## Powerwall no longer feeds your car when its planned charge is refused

On Tesla Powerwall sites where PowerSync is charging your car (for example a Smart Schedule session), a planned battery charge can still be refused, for example when the import limit is set only in PowerSync under Tariff control, or the Gateway's settings can't be read. PowerSync then left the Powerwall in self-consumption, so during a cheap or free window it discharged into the car instead of keeping its energy for later.

PowerSync now holds the Powerwall at its current charge while the charge is refused (the same backup-reserve hold as Preserve Home Battery), and the house and car run from the grid. Once the car stops, the planned charge goes ahead as normal. Update through HACS and restart Home Assistant.
