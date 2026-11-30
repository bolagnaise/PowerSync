<!-- release: v2.12.1909 -->

## Tesla Bluetooth charging no longer needs Teslemetry or Fleet data to start

With Tesla control set to Both, Smart Schedule could refuse to start a car over Bluetooth with "no fresh charge-current reading". The bridge doesn't republish an unchanged charge current, so PowerSync asked the cloud for a reading instead, and the start failed whenever that read failed (for example, a Teslemetry account out of credits). PowerSync now uses the bridge's own timestamped report of the car's charge current, as long as it comes from the car's own bridge and shows the same value.

## A command to an offline Tesla no longer holds its charging

When Tesla's servers answered a charging command with "The vehicle is not 'online'", PowerSync treated the command as possibly delivered and held all charging commands for that car. The app showed "Charging control paused". A command Tesla rejects this way is now recorded as not sent. Cars that already have this hold are released automatically once the car's own Bluetooth bridge reports that it is not charging.

## A failed charger check no longer blocks Smart Schedule

When a Wall Connector reports less current than configured (for example with power sharing), PowerSync briefly checks the charger at 5 A. If that check could not start the car, it kept control of the charger until Home Assistant restarted, and Smart Schedule could not start charging. The check now always hands the charger back.

Update through HACS and restart Home Assistant.
