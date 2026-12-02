<!-- release: v2.12.1946 -->

## Powerwall no longer stays locked after a forced discharge when Tesla's cloud is slow

After a Powerwall forced discharge, PowerSync could block all battery control, the optimiser and Monitoring Mode for hours. This happened when the export setting is read from Tesla's cloud and was already "Battery OK" before the discharge. The discharge never changed that setting, so there was nothing to put back. PowerSync still waited for a fresh cloud reading of it, and if Tesla's cloud didn't answer in time the cleanup never finished. It now treats an unchanged export setting as already restored. A setting PowerSync did change is still confirmed with Tesla's cloud before control is released.

When a Powerwall restore can't finish, the Home Assistant log now has a warning naming the step that isn't confirmed. Repeats of the same cause are logged at debug level, and a line is logged when the restore finishes.

If your optimiser was stuck waiting for restoration, update through HACS and restart Home Assistant. The pending cleanup finishes on its own and battery control resumes.
