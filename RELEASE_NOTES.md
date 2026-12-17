<!-- release: v2.12.2129 -->

## Grid import limit: blank uses your battery's limit, 0 means no grid import

The "Maximum grid import" setting used to treat 0 as "no limit". It now matches PowerSync Cloud:

- Leave it blank to use your battery's own limit.
- Enter 0 if no grid import is allowed. PowerSync will not plan or command grid charging.
- Enter a number to cap grid import at that many kW.

If you had 0 saved, it is changed to blank on update, so your setup keeps working exactly as before. The export limit is unchanged. Update through HACS and restart Home Assistant.
