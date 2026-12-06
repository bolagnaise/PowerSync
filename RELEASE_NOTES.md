<!-- release: v2.12.2004 -->

## Optimizer settings save without a grid import limit

On the PowerSync dashboard, the Smart Optimization settings could refuse to save when no maximum grid import was set. The form asked for a value, and entering 0 then showed "The saved values could not be confirmed." You can now leave **Maximum grid import** blank or at 0 to use the system default, and the rest of your changes save normally.

Update through HACS, restart Home Assistant and refresh the dashboard page.
