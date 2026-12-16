<!-- release: v2.12.2124 -->

## Optimizer exports resume after a Powerwall force is cleared

If a Powerwall forced export or charge was stopped outside the optimizer, PowerSync could keep reporting that the optimizer's export was still running. This happened after a manual discharge or charge, a restore to normal, or a Native Max session that was revoked. In that state it only kept extending its timer and never sent the export again, so the battery sat on self-consumption until the planned window ended.

PowerSync now notices that the Powerwall force is no longer in place and sends the planned export or charge again on the next optimizer cycle. This applies to Tesla Powerwall only. Update through HACS and restart Home Assistant.
