<!-- release: v2.12.2087 -->
## Powerwall: optimiser no longer stuck when the gateway refuses Local V1R

Some Powerwall firmware (seen on 27.2.0) now refuses local battery commands with "authorized client: operation 1770 not granted", including the request to resume normal operation. PowerSync waited forever for that resume. The optimiser logged "stale force cleanup still pending" and skipped every run, even after restarts. Switching Preferred battery control to Tariff failed for the same reason.

Every local command is a lease of at most 30 seconds. When the gateway refuses the resume as not permitted, PowerSync now waits until any command it might have accepted has expired, then treats the local action as finished. After an update and restart, this takes about 45 seconds. Automatic then falls back to Tariff, and switching Preferred battery control to Tariff works again. Any other unconfirmed resume still keeps cleanup pending, as before.

If your gateway refuses Local V1R, set Preferred battery control to Tariff until local control works again. Update through HACS and restart Home Assistant.
