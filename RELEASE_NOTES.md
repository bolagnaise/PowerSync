<!-- release: v2.12.2071 -->

## No "started" alert for a car that is waiting its turn

When one Tesla is already charging in a Smart Schedule window, a second Tesla's schedule waits at 0 A until the site has room for it, and PowerSync sends it no charging command. PowerSync still sent an "EV Charging: <car> started" alert for the waiting car, so it looked as if both cars were charging. This was most noticeable after a Home Assistant restart, when a sleeping car's cable status is briefly unknown and its schedule resumes alongside the charging car.

The waiting car no longer gets a "started" alert. A car that is actually charging still gets one. Update through HACS and restart Home Assistant.
