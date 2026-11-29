<!-- release: v2.12.1900 -->
## DC Solar Curtailment no longer stays "Active" after a restart

On Tesla Powerwall sites, if Home Assistant restarted or PowerSync reloaded while PowerSync had last set grid export to "never", the DC Solar Curtailment sensor could keep showing "Active" afterwards. This happened even though the Powerwall was exporting normally and every check reported normal operation. PowerSync now uses the Powerwall's actual export setting at the next check, usually within 5 minutes, and the sensor and grid export status show it. Update through HACS and restart Home Assistant.
