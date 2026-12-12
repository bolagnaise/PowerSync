<!-- release: v2.12.2092 -->

## Cost Neutral: keep the plan running when debug logging is on and a car is plugged in

With debug logging turned on, a Cost Neutral re-plan could stop with "Battery optimizer solver failed: 'list' object has no attribute 'vehicle_id'" while a car was plugged in. When that happened PowerSync fell back to a simple self-consumption hold for that cycle instead of keeping the previous plan. The extra debug details that caused it now record each car correctly, and a problem writing them can no longer stop the plan.

This only affected installations with debug logging enabled. Nothing changes in how your battery or car is controlled. Update through HACS and restart Home Assistant.
