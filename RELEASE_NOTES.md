<!-- release: v2.12.2064 -->

## Free HA optimiser trial without a card

When you start an HA optimiser trial, PowerSync can now skip the card if it recognises your battery system. With each access check, the integration sends your battery system's serial and a hashed Home Assistant ID. PowerSync stores only keyed hashes of these, never your credentials or tokens. Each system and each Home Assistant gets one free trial. If PowerSync can't identify your system, signup still asks for a card. Tesla systems count once you've signed in through PowerSync's Tesla login. Existing subscriptions are not affected.

Update through HACS and restart Home Assistant.
