<!-- release: v2.12.1918 -->

## Tesla charging no longer gets stuck on the cloud connection

With Tesla control set to Both, a charging session that once fell back to the Tesla Fleet API stayed on it. If Home Assistant then had no fresh Fleet data for the car, every later start was refused. That covered Boost, spare-solar and free-window charging, even though the car's Bluetooth bridge was working and reported the car stopped. PowerSync now checks the car's own bridge in that case and, when it confirms the car is stopped and nothing is pending, starts charging over Bluetooth.

## Smart Schedule restarts after a Boost ends

If a Boost took over from a Smart Schedule session and then finished, Smart Schedule could keep believing it was still charging the car, and never start it again in its planned window. Smart Schedule now notices that its session has ended and starts the car as planned.

Update through HACS and restart Home Assistant.
