<!-- release: v2.12.2044 -->

## Profit Max charges the battery when solar is above your export limit

With Profit Max on, PowerSync could stop the battery charging and export solar at a low rate, even when there was more solar than your **Maximum grid export** setting allows. It could repeat this every five minutes, leaving the battery nearly empty through a sunny morning.

PowerSync now charges the battery at those times unless exporting now pays enough more than exporting later. When your solar is within the export limit, Profit Max can still export it first to leave room for stronger midday solar. Update through HACS and restart Home Assistant.
