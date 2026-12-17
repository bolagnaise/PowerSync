<!-- release: v2.12.2134 -->

## Keep the home battery for the house when you start an EV charge from the dashboard

The EV card's manual **Start** now has a **Keep home battery for the house** option for Limited Grid + Solar and Full Grid + Solar. While that charge runs, the home battery won't power the car, so the car charges from solar and the grid. The battery can still charge, and the hold ends as soon as the charge stops or its time runs out.

Before this, a manual Start let the home battery help charge the car unless the optimiser decided to hold it, so the battery sometimes drained into the car. Solar Only and Boost are unchanged. Update through HACS and restart Home Assistant, then refresh the dashboard.
