<!-- release: v2.12.2022 -->

## Localvolts prices update sooner after each five-minute change

PowerSync now checks for new Localvolts prices 10 seconds after each five-minute boundary. If the import or export price isn't ready, it tries again every 10 seconds for up to three minutes, then waits for the next boundary.

## Old Localvolts prices are no longer shown as current

If new prices are late, PowerSync keeps the previous ones for up to one minute after they end. After that, the import and export price sensors show as unknown and tariff sync pauses until new prices arrive. Missing forecast prices are now left out instead of counting as zero.

Thanks to browny0 for contributing this change.

Update through HACS and restart Home Assistant.
