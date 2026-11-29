<!-- release: v2.12.1887 -->

## Tesla charging current keeps adjusting after a mode change

When a Tesla charging session that PowerSync started changed mode partway through, for example from Price Level to Solar Surplus, PowerSync could stop sending charging-current and charge-limit changes for the rest of that session. The log showed `Tesla command route is blocked (route_identity_changed)`, and Solar Surplus could not slow the car down to match the available solar.

PowerSync now carries the session over to its new mode and keeps adjusting the current. It does this only through the same car and charging control that started the session, and only when no earlier command is still unresolved; otherwise the existing safety hold stays in place. Update through HACS and restart Home Assistant.
