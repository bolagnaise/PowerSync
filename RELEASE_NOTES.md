<!-- release: v2.12.2090 -->

## Optimizer: no more "command-mode projection failed (Infeasible)" when the plan empties the battery

When a plan used the battery down to its reserve, the step that checks the plan against what the inverter will actually do could fail with "Optimizer command-mode projection failed on pass N (Infeasible)". The last time slot before the reserve only uses the energy that is left. The check then required exactly that amount again and had no room for rounding. That warning could repeat on every solve while the plan reached the reserve, and each time PowerSync kept the previous plan instead of the new one. The check now allows a few watts of tolerance in that slot, so the new plan is accepted. Battery and reserve behaviour are otherwise unchanged. Update through HACS and restart Home Assistant.
