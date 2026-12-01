<!-- release: v2.12.1921 -->

## Tesla charging current is sent again if the car didn't apply it

Tessie, Tesla Fleet and Teslemetry accept a new charging current without confirming that the car applied it. If the car stayed on its old current, PowerSync assumed its own setting had worked and never sent it again. A Price Level or Smart Schedule session could then charge at 20 A for hours while PowerSync showed 32 A. While the car is charging, PowerSync now compares the current it set with the car's own **Charge current**. If they still differ about two minutes after a change, PowerSync sends the current again. If the car keeps ignoring it, PowerSync retries less often.

Update through HACS and restart Home Assistant.
