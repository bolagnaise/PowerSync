<!-- release: v2.12.2082 -->
## Powerwall solar strings stay local

For Powerwalls paired for local control (V1R), solar string readings now come from the gateway on your network more reliably, instead of falling back to Tesla's cloud.

- **Powerwall 3**: string readings no longer stop on gateways that take a little longer to answer, and a slow string read no longer times out early.
- **At night**, a Powerwall 3 with strings in standby now shows "no active strings" from the local scan instead of re-checking through Tesla's cloud.
- **Powerwall 2 without Powerwall+ solar** no longer checks Tesla's cloud for strings it doesn't have.
- While your gateway is reachable on your network, string readings never go through Tesla's cloud. Sites paired without a gateway address still use the cloud as before.

Update through HACS and restart Home Assistant.
