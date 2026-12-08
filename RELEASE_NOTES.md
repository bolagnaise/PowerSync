<!-- release: v2.12.2039 -->

## Powerwall local export keeps running through an empty gateway reading

With local Powerwall control, an export could stop for several minutes when the gateway returned a reading with no charge level or grid status. PowerSync now keeps the current discharge command running and reads the gateway again. It also tries a second reading before giving up on starting a discharge.

PowerSync still stops if readings stay incomplete, the battery is low or the grid is disconnected. An export can also still pause when the gateway stops responding. Update through HACS and restart Home Assistant.
