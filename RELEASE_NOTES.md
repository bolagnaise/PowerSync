<!-- release: v2.12.1919 -->

## Charging resumes straight after a Boost ends

When a Boost ended, Smart Schedule could wait up to 15 minutes before starting the car again, even with plenty of spare solar. While the Boost was running, Smart Schedule counted each of its own "Boost is in control" checks as a failed start and waited longer each time. Then PowerSync waited to confirm the Boost's stop even though the car's Bluetooth bridge already reported the car stopped. Smart Schedule now just checks again on its next cycle, and a stopped reading from the car's own bridge confirms the stop straight away.

Update through HACS and restart Home Assistant.
