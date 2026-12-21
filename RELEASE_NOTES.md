<!-- release: v2.12.2172 -->

## Tesla: an old Quick EV session no longer recreates the "EV stop needs attention" hold after a restart

When a Quick EV charge ended while the car's command history was being recovered, PowerSync kept a reminder to stop that session even after recovery had proven the car stopped. After the next restart, if the car was asleep or unplugged, PowerSync sent that session's Stop again. A stock Tesla BLE bridge cannot confirm a Stop on a car that is already stopped, so each restart raised a new "EV stop needs attention" notification and a new recovery hold, which also blocked new EV starts such as Solar Only.

PowerSync now ends that reminder without sending another Stop once recovery has shown the car stopped after the session's own Stop. If the car is seen charging, or a newer charge command followed, it still sends the Stop as before. A hold already present from an earlier restart still clears through the normal recovery (for example **recover_ev_transport** or the automatic Fleet check while the car is awake). Update through HACS and restart Home Assistant.
