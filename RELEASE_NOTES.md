<!-- release: v2.12.2121 -->

## Powerwall exports no longer refuse to start when the gateway is slow to respond

When your gateway doesn't report its battery export setting locally, PowerSync checks Tesla's cloud before it starts an export. If the gateway was slow to answer the follow-up reading, that cloud check went out of date before PowerSync used it. PowerSync then treated battery export as not allowed, so a planned export could fail to start or stop partway, even though Tesla had confirmed export was allowed.

PowerSync now repeats the cloud check while it waits for the gateway, so both readings are current together. If Tesla's cloud doesn't answer, or says battery export isn't allowed, PowerSync still holds off as before. Update through HACS and restart Home Assistant.
