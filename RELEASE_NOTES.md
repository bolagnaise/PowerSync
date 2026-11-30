<!-- release: v2.12.1914 -->

## Separate AC-coupled inverter curtailment now works on Sigenergy systems

On Sigenergy systems with a separate AC-coupled solar inverter, such as a SolarEdge connected through the Sigenergy gateway, PowerSync never curtailed that inverter during negative feed-in prices if **Battery export curtailment** or Sigenergy **DC solar curtailment** was also turned on. Only the Sigenergy settings were checked, so the separate inverter kept exporting. PowerSync now curtails and restores the separate inverter on every curtailment check, alongside the existing Sigenergy DC curtailment.

## Inverter limits PowerSync didn't set are left alone

When an AC-coupled inverter limited itself, for example at its maximum output or to meet a site export limit, PowerSync could mistake that for its own curtailment and start adjusting the inverter's power limit. PowerSync now only updates limits it set itself. It also stops reapplying its limit once it has decided to restore full output, even while the inverter hasn't yet confirmed the restore.

## SolarEdge rated power is labelled in options

The SolarEdge **Rated AC power** field in the AC inverter options now has its label and help text. Set it to your inverter's real rating (for example 10000 W for a 10 kW inverter) so curtailment can match your home load accurately.

Update through HACS and restart Home Assistant.
