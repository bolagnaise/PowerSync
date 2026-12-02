<!-- release: v2.12.1938 -->

## Maximum grid charge price now saves the value you type

In Smart Optimization, the **Maximum grid charge price** field is in c/kWh, but entering 1 or less was saved as dollars. For example, 1 c/kWh became a 100 c/kWh limit and showed as 100 when you reopened the settings. Caps above 100 c/kWh also showed as a tiny cents value. Every value you enter in Home Assistant or the mobile app is now treated as c/kWh, and the setting shows what you saved.

If you entered 1 c/kWh or less before this update, the saved limit is still 100 times too high. Open the setting, type your intended value again and save. Update through HACS and restart Home Assistant.
