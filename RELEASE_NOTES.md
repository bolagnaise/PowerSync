<!-- release: v2.12.2079 -->

## Ongoing support sign-up now asks for a signed reply

When you set up ongoing support, support now answers your setup identity with a one-time sign-up code. In the Support card, under Ongoing support setup, paste it into **Support sign-up code**, choose **Create signed reply**, and post the reply back in the same private ticket. Only your Home Assistant can create that reply, so someone who copies your setup identity can no longer start a sign-up for your system. Signing the code grants no access; you still review and approve the invitation as before. Update through HACS and restart Home Assistant before setting up ongoing support.

## Debug log now shows why an optimizer plan check failed

The log line "Optimizer command-mode projection failed on pass 2" only gave the error. PowerSync kept the previous plan, but the log didn't show why the check failed. With debug logging on, PowerSync now also logs the forecasts, battery state and limits that check was given, so a downloaded log is enough for support to find the cause. Battery control is unchanged. Update through HACS and restart Home Assistant.
