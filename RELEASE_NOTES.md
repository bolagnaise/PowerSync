<!-- release: v2.12.2091 -->

## Powerwall: stop retrying local control when firmware 27.2.0 refuses it

Powerwall firmware 27.2.0 still lets PowerSync read the gateway locally, but it refuses local battery commands as not permitted, and re-pairing does not change that. PowerSync now recognises that refusal and stops trying local control for 24 hours instead of retrying it. In Automatic, the optimiser uses the Tesla tariff method during that time. In Local V1R, the optimiser waits, so switch Preferred battery control to Automatic or Tariff. A Repairs notice explains what happened and clears itself once the Powerwall accepts a local command again. Update through HACS and restart Home Assistant.
