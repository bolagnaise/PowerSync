<!-- release: v2.12.1966 -->

## Battery efficiency learning after a discarded cycle

When battery efficiency learning had to discard a cycle, it could start the next measurement at the overnight reserve level. If the battery then stopped slightly above that level on later nights, no cycle could finish, and learning could go days without accepting one. After a discarded cycle, the next measurement now starts at the middle of the battery's normal charge range, which daily cycling passes through. You can see the starting level in the Battery Power Forecast sensor's `efficiency_learning` attributes (`anchor_soc`, or `pending_anchor_soc` while learning waits).

Update through HACS and restart Home Assistant.
