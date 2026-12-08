<!-- release: v2.12.2035 -->

## Fronius: solar no longer switches on and off while the battery is charging

With AC inverter curtailment on and a negative feed-in price, a Fronius running at full output could be curtailed every few minutes once the home battery reached 90%, even though nothing was being exported. PowerSync mistook the inverter's own "throttled" status for a limit it had set itself. It now leaves solar running while the battery takes it all.

Solar is still curtailed when the site actually exports at a negative price, when the battery is full, or when the import price is negative. Update through HACS and restart Home Assistant.
