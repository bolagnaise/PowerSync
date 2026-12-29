<!-- release: v2.12.2244 -->

## CovaU SolarMax allowances work with daily grid meters

If your CovaU import or export meter is a daily sensor, such as Sigenergy's daily grid import, its return to zero around midnight could be treated as a meter fault. Free import and premium export were then switched off for the rest of the day, and **Tariff today** said the remaining allowance could not be verified.

- A daily meter resetting outside your allowance hours no longer switches the allowances off.
- If a meter drops during your allowance hours, PowerSync still uses the standard rates until the next day, because it can't tell how much you've used.
- Custom tariffs with a daily free-import allowance get the same fix when they use your system's daily grid import total.

You don't need to change your meters. Update through HACS and restart Home Assistant. If today's allowance is already unverified, it becomes available again after midnight.
