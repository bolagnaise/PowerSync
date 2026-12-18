<!-- release: v2.12.2139 -->

## Tesla force discharge no longer fails with "Native Max command readback was not confirmed"

With Preferred battery control set to Automatic, a force discharge (from the optimiser or the force discharge action) could fail with "Native Max command readback was not confirmed", even though Tesla reported that battery export was allowed. Just before PowerSync sends the export tariff, it checks your Tesla export setting again. A background safety check could re-read the same setting at that moment. Its read then replaced the answer PowerSync had just received, so PowerSync fell back to an older reading and cancelled the export as unsafe.

PowerSync now keeps its own fresh reading while the background check finishes. If Tesla reports that export is no longer allowed, the discharge is still refused. This affects Tesla Powerwall systems using Automatic battery control. Update through HACS and restart Home Assistant.
