<!-- release: v2.12.2191 -->

## Overnight battery export no longer stops early when the plan also charges from the grid

With **Export Boost** or another priority export window, PowerSync could stop selling battery energy partway through the night, even though the next day's solar would refill the battery. This happened when the plan also included a short grid charge, for example while **Controlled Powerwall Calibration** was running. PowerSync then counted only the grid charge as refill and ignored the solar.

It now counts both, so the battery can keep exporting when the forecast shows it will refill. Your minimum discharge level and export limits still apply.

Update through HACS and restart Home Assistant.
