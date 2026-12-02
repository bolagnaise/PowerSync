<!-- release: v2.12.1937 -->

## Away cars on a local trip are planned home tonight

If a car was away and PowerSync had no usual return time for it on that weekday, for example because you took a different car than usual, the Away cars card said "No sign it is coming home" and tonight's plan left that car out, even when it was only a short drive from home. Now a car within 100 km of home that has enough range to get back is treated as a local trip. Its charging is planned from 6 pm, or from when it can get home if that is later. Cars further away, or without enough range to get home, are handled as before. Navigating home, your own answer and a learned return time still take priority.

The Away cars card also has a new "Home tonight" button next to "Not home tonight". It plans the car's charging from this evening and lasts until it arrives or 10 am the next morning. Update through HACS and restart Home Assistant.
