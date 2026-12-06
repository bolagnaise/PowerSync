<!-- release: v2.12.1996 -->

## Separate solar inverter curtailment no longer stops the battery charging

If PowerSync curtails a separate solar inverter by matching its output to your house load, the battery could get stuck below full. While the battery was idle, the limit only allowed enough solar for the house, so the battery never started charging and the limit never lifted. PowerSync now lifts the limit when solar is held at it and the battery has room, so the spare solar goes into the battery. If the battery still doesn't take it, curtailment comes back and PowerSync waits 10 minutes before trying again. Zero-export limits that don't cap solar are unchanged. Update through HACS and restart Home Assistant.
