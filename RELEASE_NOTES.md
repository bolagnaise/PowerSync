<!-- release: v2.12.2171 -->

## Turning off Smart Optimization now releases the optimizer's hold reserve

When you turned off the **Enable Smart Optimization** switch in Home Assistant while the optimizer was holding a Tesla Powerwall at a raised backup reserve (an idle hold), the reserve was not put back. PowerSync reloaded before the optimizer could restore it, so the raised reserve stayed on the Powerwall until you changed it yourself. The switch now stops the optimizer and restores the reserve and normal operation before it reloads, the same way turning optimization off from the app already worked.

This affects anyone who turns off Smart Optimization from the Home Assistant switch, most visibly Tesla Powerwall users during an idle hold. Update through HACS and restart Home Assistant.
