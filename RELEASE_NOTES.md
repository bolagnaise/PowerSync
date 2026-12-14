<!-- release: v2.12.2109 -->

## Sungrow: the battery goes back to normal after a manual charge or discharge ends

**When a manual Force Discharge or Force Charge on a Sungrow ran out while the optimiser's plan was also exporting or charging, PowerSync could leave the inverter in its forced mode.** Once the plan moved on, the optimiser believed the battery was already in self-consumption and sent nothing. At the reserve level the battery then sat idle while solar exported to the grid, even though the plan showed Solar charge. This was most likely on SH-RS models, where PowerSync cannot read back the inverter's EMS mode to catch it.

A manual force now always restores normal operation when its timer ends. The optimiser then applies its own plan from there. Charges and discharges that the optimiser started itself are unchanged.

Update through HACS and restart Home Assistant. If your Sungrow is stuck like this now, use Restore Normal once.
