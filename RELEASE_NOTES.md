<!-- release: v2.12.2089 -->

## Powerwall: no-limit Tariff charging needs a current gateway reading

v2.12.2088 lets Tariff charging run beside a Solar Surplus or other managed EV session when the site has no import limit. That exemption now needs a current reading of the gateway's site limits: if the paired gateway is unreachable, or its settings were not read in the last 30 seconds, PowerSync keeps the existing EV headroom protection until a fresh reading confirms there is no limit. A gateway settings read that fails no longer interrupts the charge request with an error. Update through HACS and restart Home Assistant.
