<!-- release: v2.12.2208 -->

## Remove a Powerwall import or export limit

You can now remove the Powerwall gateway's grid import or export limit completely. Before, you could only change it to another number. In **Controls → More controls → Site limits**, tick **Remove import limit** or **Remove export limit**, then apply and confirm the warning. PowerSync reads the setting back from the gateway to check it. **Restore previous site limits** puts the old value back.

Only remove a limit if your network approval allows it. PowerSync's own **Maximum grid import** and **Maximum grid export** settings still apply if you have set them. Fixed battery power targets still need an import limit to check against, and ones that export also need an export limit, so set those if you use them.

## Confirming a new gateway that has no limits

After re-pairing, confirming a gateway with no site limits made PowerSync plan with 0 W of grid import and export. It now plans with no gateway limit. If you already confirmed a gateway like this, tick both **Remove** boxes once and apply to correct it.

This needs a paired local Powerwall connection. Update through HACS and restart Home Assistant.
