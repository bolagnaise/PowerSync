<!-- release: v2.12.1899 -->
## No false "EV stop needs attention" warning while another charging mode is in charge

When one EV charging mode, such as Scheduled charging, wanted to stop the charger while another mode, such as Smart Schedule, was in control of it, PowerSync correctly left the charger alone. It still showed "PowerSync: EV stop needs attention", as if a stop had been tried and failed. That warning no longer appears in this case. It still appears when a stop PowerSync actually sends fails, or when the car keeps charging after one. Update through HACS and restart Home Assistant.

## An away car's reservation is released only when it is really away

v2.12.1897 released the headroom reserved for a car once its location showed it away for two minutes. It could count a remembered "away" reading after the car's tracker went offline, so a car that had come home could lose its reservation. Now only a current location report from the last 30 minutes counts, and a Tesla Bluetooth bridge that is connected to the car, or has heard from it in the last few minutes, overrides an "away" tracker.
