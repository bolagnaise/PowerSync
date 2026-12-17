<!-- release: v2.12.2133 -->

## Tesla charge limits sync again after Home Assistant restarts, and Learn from my trips no longer lowers your target

Smart Schedule keeps a Tesla's charge limit and its target in step. That sync stopped a few seconds after each Home Assistant start. Until the next restart, a limit changed in the Tesla app or on the car was ignored, and a target changed in PowerSync was not sent to the car. It now keeps running.

Learn from my trips could also lower a car's target, for example from 80% to 50%. A car sitting at 61% then skipped charging overnight. Learning now only raises the target: the target you set is the floor. If you change the limit on the car itself, PowerSync uses it as the target and Learn leaves it alone until you next set the target in PowerSync. Update through HACS and restart Home Assistant. If Learn lowered your target, set it back in Smart Schedule.
