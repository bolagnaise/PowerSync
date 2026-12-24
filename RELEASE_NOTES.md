<!-- release: v2.12.2204 -->

## Powerwall idle hold no longer stops when solar exceeds home load

With local Powerwall control, PowerSync could refuse to hold the battery idle once solar production rose above the home's use. The log showed "Fixed battery output would exceed the site export limit or permission", and Battery Mode could flip between modes. This affected sites where the battery is not allowed to export, or where PowerSync's own export limit was lower than the spare solar.

An idle battery exports nothing, so the hold now starts and continues while spare solar goes to the grid. An export limit set on the Powerwall gateway itself is still respected.

Update through HACS and restart Home Assistant.
