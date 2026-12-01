<!-- release: v2.12.1916 -->

## Powerwall export resumes after an interrupted stop

On Tesla Powerwall with **Tariff** control, a stop at the end of a planned export could fail to finish, for example when Tesla didn't confirm one of the settings straight away. If a newer optimizer plan then kept exporting, PowerSync could leave the Powerwall in self-consumption for hours. It refused every later export or charge while waiting for a cleanup that never ran again, until Home Assistant restarted.

PowerSync now finishes the interrupted stop first and then applies what the current plan asks for. If Tesla still doesn't confirm the stop, PowerSync tries again on the next optimizer cycle instead of staying stuck. Local V1R control is unchanged.

Update through HACS and restart Home Assistant.
