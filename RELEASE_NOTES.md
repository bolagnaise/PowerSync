<!-- release: v2.12.2042 -->

## Solar curtailment card no longer shows "Configuration error"

The dashboard's **Solar curtailment** card needed a separate HACS card called button-card. Without it, the card showed "Configuration error" instead of your curtailment status. The card is now built into PowerSync, so you do not need to install anything else.

This changes the display only. It does not change when or how PowerSync curtails solar. Update through HACS, restart Home Assistant, then refresh your browser.
