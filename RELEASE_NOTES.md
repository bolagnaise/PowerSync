<!-- release: v2.12.1925 -->

## Powerwall force charge and export continue when the gateway drops off Wi-Fi

With the **Auto** control method, PowerSync reads the Powerwall gateway on your network before it forces a charge or export. If the gateway could not be reached at that moment, for example during a Wi-Fi dropout, the command failed and that charge or export slot was lost. PowerSync now uses Tesla cloud tariff control for that slot instead, the same route the **Tariff** method uses. While the gateway stays unreachable, the slot keeps renewing from the cloud. Once the gateway responds again, the next slot goes back to local control.

If an earlier local session still needs its settings restored, PowerSync waits for that restore to finish rather than overwriting it from the cloud.

Update through HACS and restart Home Assistant.
