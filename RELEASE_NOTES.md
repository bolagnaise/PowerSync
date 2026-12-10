<!-- release: v2.12.2067 -->

## Powerwall gateway faults no longer retry Local V1R straight away

Some Powerwall gateways stop responding for a while after a local V1R command fails. PowerSync used to send the next optimiser command to the gateway straight away, which could keep it struggling.

- **Automatic:** after a gateway fault, the optimiser uses Tariff control for the next hour, then tries local control again.
- **Local V1R:** PowerSync still never switches to Tariff by itself. It now waits 15 minutes before the optimiser sends another local command, and shows a notification suggesting Automatic if the gateway keeps failing.

Commands you start yourself are never held back.

Update through HACS and restart Home Assistant.
