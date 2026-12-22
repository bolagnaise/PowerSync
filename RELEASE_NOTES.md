<!-- release: v2.12.2187 -->

## Scheduled auto-update installs the newest release

When Home Assistant already listed a PowerSync update, the scheduled auto-update installed that listed version, even if newer releases had come out since. You could end up several versions behind and still see an update waiting after the restart.

Auto-update now checks for the latest published release first and installs that. If the check fails, it installs the listed update as before.

This takes effect once this version is running, so the update that installs it can still pick an older release. To get it straight away, update through HACS and restart Home Assistant.
