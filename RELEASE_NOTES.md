<!-- release: v2.12.1957 -->

## Solar Surplus no longer holds back exported solar for a full home battery

With **Parallel Charging** on, Solar Surplus keeps the **Max Battery Charge Rate** for the home battery while the battery is charging. Near full, a battery often takes only a few hundred watts, but the whole rate was still held back. The rest of the solar went to the grid, and the car stayed stopped. For example, a 15 kW reserve with a Powerwall at 98.9% taking 0.4 kW kept a car off while the site exported 7 kW.

Now, when the site is exporting while the battery charges, PowerSync takes that as the most the battery will accept and holds back only that much. It remembers that rate once the car starts using the export, so the car is not stopped again a moment later. The full reserve comes back once the battery falls more than 1% below where that rate was measured. Below your minimum battery level, the full reserve still applies.

This applies to both surplus calculation methods. Update through HACS and restart Home Assistant.
