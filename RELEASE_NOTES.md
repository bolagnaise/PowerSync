<!-- release: v2.12.2222 -->

## Updates no longer show as "not installable"

PowerSync checks GitHub for new versions every hour, but the Marketplace can take up to two days to notice them. Until it did, Home Assistant listed the new version as "not installable", and a re-download was the way around it.

- PowerSync's own update entry now has an **Install** button. It asks the Marketplace or HACS to download that version straight away.
- The entry clears once the download finishes, instead of still showing the old version until you restart.
- If auto update is on and a downloaded version is still waiting for a restart, the scheduled run now restarts Home Assistant to finish it.
- Auto update only installs PowerSync itself. It no longer picks up other update entries with PowerSync in the name, such as Bluetooth bridge firmware.

If this version shows as "not installable", update from the PowerSync page in the Marketplace or HACS one last time.

## Tesla charging on a shared circuit

- When solar charging ends, PowerSync no longer wakes a Tesla on Bluetooth that is already stopped and asleep. On a shared circuit, waking it could halve the other car's charging speed.
- With **Chargers share one circuit** on, spare solar no longer starts a second car while another car is on a Boost or a timed charge you started. A car that is already charging carries on, and planned grid charging can still start.

Install the update and restart Home Assistant.
