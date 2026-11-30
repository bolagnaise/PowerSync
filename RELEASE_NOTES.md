<!-- release: v2.12.1913 -->

## Boost and Smart Schedule start Tesla cars over Bluetooth reliably

A Boost or Smart Schedule start over Bluetooth could still be refused with "Waiting for shared site charging headroom", even when the house was using almost no grid power. One of PowerSync's final checks before starting still required a recent update from the car's charge-current setting, which the Bluetooth bridge doesn't resend while the value is unchanged. It now uses the bridge's timestamped report of that setting, as the earlier checks already do.

A refused start also no longer blocks the next Boost. Previously, after one refusal, every retry failed with "Previous Boost start recovery remains pending" until the original Boost time ran out.

Update through HACS and restart Home Assistant.
