<!-- release: v2.12.2057 -->

## Lighter Powerwall local polling when the gateway struggles

PowerSync now reads Powerwall 3 component data (used for solar string and component diagnostics) every 30 seconds instead of every 2 seconds. When the gateway times out or returns incomplete readings, PowerSync slows its regular local reads to 4, 8 and then 10 seconds, and returns to 2 seconds after the next complete reading. This makes a busy gateway less likely to stall, for example during local battery dispatch.

Battery dispatch commands still take a fresh reading before each command. Solar string and component values may update up to 30 seconds apart. Update through HACS and restart Home Assistant.
