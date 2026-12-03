<!-- release: v2.12.1956 -->

## Powerwall V1R Components sensor no longer fills the Home Assistant database

**V1R Components** used to update its timestamp on every local Powerwall poll (every 2 seconds). Each update added a recorder row, which on some systems came to hundreds of thousands of rows and more than 100 MB.

It now updates at most once a minute, and still changes straight away when it becomes unavailable or recovers. PowerSync optimisation and control never used this sensor's history, so nothing else changes. Rows already recorded expire under your normal recorder retention.

Update through HACS and restart Home Assistant.
