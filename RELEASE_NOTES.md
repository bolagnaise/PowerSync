<!-- release: v2.12.2231 -->

## Battery controls remember the time you pick

On the dashboard's **Battery controls** card, the time you picked under **Run for** was not fully saved. When you reopened the dashboard, it went back to 30 minutes. The separate **Force Charge** switch also stayed on its old time, usually 30 minutes.

Times up to 4 hours are now remembered, and the **Force Charge** and **Force Discharge** switches use the same time. If you set a duration elsewhere that has no button on the card, such as 45 minutes, the card now uses that too.

The **8h** and **12h** buttons still apply only until you reopen the dashboard. Check the time shown above the buttons before you confirm. This applies to every battery brand that uses the Battery controls card. Update through HACS, restart Home Assistant and refresh your browser.
