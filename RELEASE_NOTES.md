<!-- release: v2.12.1997 -->

## Recover EV charging headroom now clears an unconfirmed Tesla Fleet command

If Tesla never confirmed a charging command, PowerSync could keep a charging reservation for that car even after charging had ended. That reservation blocked battery export and discharge, and the dashboard showed "Car charging, battery held". Automatic recovery waited for fresh data from the car, but Tesla Fleet only updates every ten minutes, so it never got enough readings. Running **PowerSync: Recover EV charging headroom** with **Allow provider refresh** now reads the car directly. If the car shows it is stopped, PowerSync clears the reservation. The action never sends a command to the car and never wakes it. If the car is asleep, open the Tesla app to wake it, then run the action again. Update through HACS and restart Home Assistant.
