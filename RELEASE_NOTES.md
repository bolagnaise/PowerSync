<!-- release: v2.12.2214 -->

## Cars sharing one circuit are planned at the full circuit rate when the other car isn't charging

Tesla Wall Connectors that share power offer each plugged-in car only its half of the circuit while the cars sit idle, for example 16 A each on 32 A. Smart Schedule planned the whole night at that half rate, even when the other car had nothing to charge. Charging started earlier than it needed to, and a departure target could look tight or out of reach.

With **Chargers share one circuit** on, Smart Schedule now plans each car at the full circuit limit, minus whatever the other car has planned. If both cars need the same hours, each keeps at least its even share. Charging commands still follow the amps the charger offers at that moment, so the circuit limit is respected as before.

If a car charges alone for 25 minutes and is still offered no more, its plan goes back to the lower rate.

This applies to two or more Teslas plugged in at home with **Chargers share one circuit** turned on. Update through HACS and restart Home Assistant.
