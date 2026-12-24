<!-- release: v2.12.2197 -->

## Smart Schedule no longer keeps retrying a Tesla that has finished charging

A Tesla that has reached its charge limit can drop a percent or two and still report **Complete**, because it doesn't restart that close to the limit. Smart Schedule saw the car below its target and kept trying to start it. The attempts didn't charge the car, but they repeated every few minutes and filled the log and decision history.

Smart Schedule now treats the car as finished when it reports Complete and is within 2% of your target. The decision shows **Car reports charge complete**, with the current level and target. Further below the target, or when the car no longer reports Complete, Smart Schedule starts charging as before.

This applies to Teslas controlled by Smart Schedule. You don't need to change any settings.

Update through HACS and restart Home Assistant.
