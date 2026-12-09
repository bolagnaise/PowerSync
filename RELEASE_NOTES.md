<!-- release: v2.12.2049 -->

## Optimiser settings use the same groups everywhere

Smart Optimization settings are now grouped the same way in **Configure**, the PowerSync dashboard and the mobile app:

- **Grid charging**: whether the optimiser may charge from the grid, plus its price cap, charge level cap and blackout windows.
- **Battery export**: the minimum battery export price.
- **Site limits & dispatch**: maximum grid import and export, and how the plan is carried out (spread import and export, idle, Monitoring Mode).

The dashboard's Smart Optimization settings now list every optimiser setting they can change under these headings, including the daily supply charge and the Charge by time target. Amber's Export Boost "Minimum floor" is now called **Export boost price floor**, so it isn't confused with the optimiser's minimum battery export price. Your saved values and the optimiser's behaviour are unchanged. Update through HACS and restart Home Assistant.
