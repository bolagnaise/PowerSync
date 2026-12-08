<!-- release: v2.12.2031 -->

## No more "stopped" messages for cars that weren't charging

With more than one car at home, PowerSync could send a "stopped" notification for a car that was only waiting for solar. It now sends one only for a car that was charging, or when you stop it yourself.

A car that had already paused because solar dropped won't send another message when its charging window ends. Update through HACS and restart Home Assistant.
