<!-- release: v2.12.2235 -->

## Powerwall plans now show solar charging during a manual discharge

v2.12.2233 was meant to include solar charging above your export limit when you run a manual discharge. The optimizer worked it out correctly, but the last step before the plan was displayed removed it again. The plan still showed the battery staying flat during the discharge, and then showed it running empty in the evening because the stored solar was missing.

The displayed plan now keeps that charging. For example, with 8.4 kW of solar, 1.4 kW of home use and a 5 kW export limit, it shows about 2 kW going into the battery and the charge level rising. The evening and overnight forecast then starts from the correct level.

This applies to Tesla Powerwall when PowerSync knows your export limit. It does not change how the manual discharge itself runs, and other battery brands are unchanged. Update through HACS and restart Home Assistant.
