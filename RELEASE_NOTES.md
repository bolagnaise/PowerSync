<!-- release: v2.12.1953 -->

## Boost no longer fails on a car that has already started charging

When Boost took over from a running Solar session, the car could start charging from Boost's own start before Boost had claimed it. PowerSync read that as the car ignoring the Solar stop just before, handed the car to "external control" and reported **Boost start did not complete**, even though the car was charging. A second Boost press was then refused with "Previous Boost start recovery remains pending".

- Charging that starts while a PowerSync start is running is now treated as that start.
- If the car reports charging after a Boost start, the Boost counts as started and stops at its normal end time. A later Boost press is no longer refused once the car has confirmed the earlier start.
- When a charging start is refused, the log now names what took over the car instead of "without a specific reason".
- Each stop reason is logged once, and again after 30 minutes if it repeats, not every 30 seconds.

Update through HACS and restart Home Assistant.
