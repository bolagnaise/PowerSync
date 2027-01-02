<!-- release: v2.12.2270 -->

## Energy flow card: no more false 0 V and 0.0 A on the roof

The small solar labels on the roof, such as DC SOLAR, could show 0 V and 0.0 A while your panels were producing power. The card had no voltage or current reading for that label and showed zeros instead.

Those lines are now left out when there is no reading. If you have set voltage or current sensors on the card, their values still show. This only changes what the card draws, not your solar or battery.

Update through HACS and restart Home Assistant. If the zeros are still there, refresh the browser page or reopen the Home Assistant app.
