<!-- release: v2.12.2240 -->

## A refused Powerwall setting no longer blocks later changes

With a paired Powerwall using local control, the gateway can refuse a settings change, such as the switch back to self-consumption. PowerSync treated that refusal as an unknown result and blocked every later settings change, including reserve and grid charging, until you resumed it by hand.

- When the gateway clearly refuses a change, PowerSync now sends that change through Tesla's cloud and carries on.
- If the reply is lost or unclear, PowerSync still stops and shows the Repairs notice, because the old change could still apply later.
- The log now records the type of reply and the error code, so an unclear reply can be traced.

If you already have a blocking notice, follow its recovery steps once; updating doesn't clear it. Update through HACS and restart Home Assistant.
