<!-- release: v2.12.2246 -->

## Tell PowerSync your export limit is already enforced

If your network or inverter holds your export limit, a Powerwall no longer needs its own limit set for the plan to keep exporting while solar alone fills that limit.

- Turn on **Export limit is enforced by my network or inverter** in Configure → Smart Optimization → Site limits & dispatch. It sits next to **Maximum grid export**, which must also be set.
- It is off by default, so nothing changes unless you turn it on.
- Turn it on only if something outside PowerSync really holds export to that value. If not, the battery can export above it.

This applies to Tesla Powerwalls using **Tariff** control (including when **Automatic** picks it) while the battery is above your reserve. The option is hidden when PowerSync already finds a Powerwall limit that covers your setting.

Update through HACS and restart Home Assistant.
