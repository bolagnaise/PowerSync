<!-- release: v2.12.2078 -->
## Tesla: Stop reaches the car while an earlier command is being checked

When a Tesla Fleet or Teslemetry start command got no reply, PowerSync holds that car's controls until it can confirm what happened. On cars that appear in both Tesla Fleet and Teslemetry, a Stop sent during that hold could go to the other integration's charge switch, where PowerSync's own safety check refused it. The car then kept charging when the plan said to wait, with PowerSync logging "stop was not confirmed" every 30 seconds.

A Stop now goes through the same integration and charge switch as the unanswered command, so the car stops. Starts, amps and limit changes still wait until the earlier command is cleared up. Update through HACS and restart Home Assistant.
