<!-- release: v2.12.1898 -->
## No false "EV stop needs attention" warning while another charging mode is in charge

When one EV charging mode, such as Scheduled charging, wanted to stop the charger while another mode, such as Smart Schedule, was in control of it, PowerSync correctly left the charger alone. It still showed "PowerSync: EV stop needs attention", as if a stop had been tried and failed. That warning no longer appears in this case. It still appears when a stop PowerSync actually sends fails, or when the car keeps charging after one. Update through HACS and restart Home Assistant.
