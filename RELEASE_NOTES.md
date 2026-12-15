<!-- release: v2.12.2119 -->

## Battery details now show charged energy on Tesla systems

On Tesla Powerwall systems, the Battery details view on the PowerSync dashboard showed Charged as 0.0 kWh for every Day, Week, Month and Year view, and the charge bars were missing from the chart. Tesla reports battery charging separately for grid, solar and generator energy, and PowerSync was not adding those together.

Charged totals and the charge bars below the line now show the energy Tesla recorded. Discharged totals are unchanged. Update through HACS and restart Home Assistant.
