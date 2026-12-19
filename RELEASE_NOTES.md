<!-- release: v2.12.2143 -->

## Tesla backup reserve no longer creeps up after a charge or discharge

When PowerSync finishes a Tesla force charge or discharge, it briefly sets the backup reserve 1% higher and then sets it back to your value. Tesla's app shows your value, but Tesla's cloud can keep reporting the 1%-higher value for hours. PowerSync could then mistake that reading for a reserve you chose yourself, so the reserve it restored rose by 1% after each charge or discharge.

PowerSync now recognises that leftover reading and keeps your reserve. If you later change the reserve in the Tesla app, PowerSync still picks up the new value. Update through HACS and restart Home Assistant.
