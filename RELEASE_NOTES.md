<!-- release: v2.12.2046 -->

## Backup / V2X settings tucked away unless you use them

The Smart Optimization settings showed Backup / V2X fields with values filled in and marked required. Those values were defaults, and they had no effect: with the energy allowance at 0 the feature is off.

The fields now sit in their own collapsed **Backup / V2X source (optional)** group and are no longer required. Leave the allowance at 0 unless you have a home backup source or a bidirectional EV that can power the house. Your settings and the optimiser's behaviour are unchanged. Update through HACS and restart Home Assistant.
