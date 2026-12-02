<!-- release: v2.12.1932 -->

## GoodWe: an export limit switched back on stays on

Before v2.12.1924, PowerSync switched off the GoodWe export limiter at the start of each battery export and set the limit to 65,535 W, GoodWe's "no limit" value. The GoodWe integration shows that value as 0 W. If you then switched the limiter back on without entering a new limit, PowerSync read it as a 0 W zero-export hold and switched it off again at the next battery export.

PowerSync now recognises a limiter left at 65,535 W and leaves it as it is. A real 0 W zero-export hold is still released before an export.

If your GoodWe export limit shows 0 W with the switch off, enter the limit you want, turn the switch on, and PowerSync will leave it alone. Update through HACS and restart Home Assistant.
