<!-- release: v2.12.2047 -->

## Grid charging settings are easier to tell apart

There were two controls called "Grid charging", one for the Powerwall and one for Smart Optimization. They now have different names. **Allow optimiser to charge from grid** decides whether PowerSync plans battery charging from the grid. **Powerwall grid charging** is Tesla's own charge-from-grid setting. Each one's help text points to the other.

**Minimum battery export price** was never removed. It was in a collapsed section that was hard to find. That section is now called **Grid charging, export price & site limits**. The dashboard's Smart Optimization settings also show **Minimum battery export price** and **Maximum grid charge price**, so you no longer have to open Configure to change them. Your saved values are unchanged and still apply. Update through HACS and restart Home Assistant.
