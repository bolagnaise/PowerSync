<!-- release: v2.12.2179 -->

## Solar charging now starts while a Tesla is running cabin overheat protection

If a plugged-in Tesla was stopped but drawing a little power, for example for cabin overheat protection or climate, PowerSync could mistake that for charging. It kept adjusting the charging amps and never started the solar charge. PowerSync now recognises this as the car's own background use and starts charging once there has been enough spare solar for your usual start delay.

Applies to Tesla vehicles charging from solar surplus, including Smart Schedule solar windows. No settings need changing. Update through HACS and restart Home Assistant.
