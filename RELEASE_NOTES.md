<!-- release: v2.12.2243 -->

## CovaU SolarMax allowances survive a brief gap in grid readings

If PowerSync tracks your CovaU allowances from live grid power, one missed reading could switch off both free import and premium export for the rest of the day. **Tariff today** then said the remaining allowance could not be verified.

- PowerSync now keeps the allowances available through gaps of up to 10 minutes. When readings return, it estimates the energy used during the gap and counts it.
- After a longer gap, PowerSync still uses the standard rates until the next day, because it can no longer tell how much allowance is left.

This affects CovaU SolarMax plans where an import or export energy meter is not selected. Selecting both meters in the CovaU settings is still the most accurate option.

Update through HACS and restart Home Assistant. If today's allowance is already unverified, it becomes available again after midnight.
