<!-- release: v2.12.2098 -->

## Smart Optimization: lower export floor before cheap or free charging

With **Auto-apply optimizer reserve** on, the floor worked out to get through the night also held the battery back in the morning, even when a free or cheap charging window (for example GloBird ZeroHero or an Amber midday dip) was a few hours away. On the day of such a window, the floor now eases down beforehand to what the window can refill to 100% (or your Grid charge SoC cap). That's worked out from the battery's charge rate from the grid alone, with a 5% margin and the home use still to come before the window.

It never goes below your Minimum discharge level. The plan is kept only if it still refills by the end of the window, and the normal floor returns when the window starts. This applies in every optimiser mode. Reserve details on the dashboard shows the eased floor as **Floor before cheap charging**.

Update through HACS, restart Home Assistant and refresh the dashboard.
