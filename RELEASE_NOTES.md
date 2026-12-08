<!-- release: v2.12.2034 -->

## Cost Neutral: fewer "Infeasible" warnings

With the Cost Neutral battery goal, the log could repeat "Optimizer command-mode projection failed on pass 2 (Infeasible)". A tiny rounding difference made PowerSync reject its own final check of the plan. It then used the plan from before that check, so the optimizer kept running. That check now completes.

This does not make Cost Neutral faster on slower devices such as a Raspberry Pi 4. Update through HACS and restart Home Assistant.
