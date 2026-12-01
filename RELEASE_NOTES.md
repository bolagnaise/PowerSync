<!-- release: v2.12.1920 -->

## SolarEdge curtailment covers follower inverters

On SolarEdge sites with a leader and follower inverters, PowerSync only curtailed the inverter it was connected to, so the followers kept producing and exporting during negative feed-in prices. A new optional **Follower unit IDs (leader/follower sites)** setting lists the followers' Modbus unit IDs, for example `2` or `2, 3`. PowerSync then applies the same limit to every unit through the leader's connection, for full curtailment, load-following and the negative-import solar stop, and only treats a restore as finished once every unit is back at 100%.

Set it in **Configure → Advanced → AC inverter curtailment** for a separate SolarEdge inverter, or in **Configure → SolarEdge connection** for SolarEdge battery systems. Set **Rated AC power** to the combined rating of all units, for example 15000 W for a 5 kW leader and a 10 kW follower. Each follower needs active-power control enabled. Single-inverter sites don't need to change anything.

Update through HACS and restart Home Assistant.
