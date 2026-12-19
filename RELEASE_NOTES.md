<!-- release: v2.12.2149 -->

## EV starts no longer fail with "Vehicle is not plugged in" when Tesla Fleet data is stale

Tesla Fleet keeps a car's last charging state while it is not being polled. After a Home Assistant restart, Solar Only and the other start buttons could refuse with "Vehicle is not plugged in" because Fleet still said "disconnected", even though the Wall Connector reported that car as plugged in and the card showed it as connected.

The start check now uses the Wall Connector's current report for the car it names, including from a separate "Wall Connector" loadpoint, before the Fleet charging state. A car that is away, or a connector that reports no car, still blocks the start. Update through HACS and restart Home Assistant.
