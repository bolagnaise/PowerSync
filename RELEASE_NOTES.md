<!-- release: v2.12.1891 -->
## Generic Charger works with an input_boolean helper as its switch

The Generic Charger settings let you pick an `input_boolean` helper as the charger switch, but PowerSync then refused to use it. Every start was logged as `Generic charger start: invalid switch entity input_boolean.…`, so no Smart Schedule, fixed schedule or optimizer window started charging.

PowerSync now turns that helper on and off directly, the same way it controls a `switch` entity. The **Charger switch entity** field now offers only `switch` and `input_boolean` entities, which are the two types PowerSync can control. Update through HACS and restart Home Assistant.
