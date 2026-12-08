<!-- release: v2.12.2038 -->

## Rename your Tesla's entities without losing charging control

If you renamed a Tesla's entities in Home Assistant after PowerSync had charged it, PowerSync could keep looking for the old name and refuse to start, adjust or stop charging. It now recognises the same car under its new entity names.

Rename entities while the car is not charging, and keep the ending of each name (for example `_charge_current`) the same. Update through HACS and restart Home Assistant.

## Give a month, get a month

The referrals card now explains that friends who sign up with your code get a free month on top of their 7-day trial.
