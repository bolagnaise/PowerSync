<!-- release: v2.12.2073 -->

## Price Level: the car starts while the optimiser charges the home battery

When the optimiser was charging your home battery from the grid, or holding a full battery during free or negative prices, PowerSync paused all automatic EV charging decisions until that charge ended. Those are the cheap periods Price Level waits for, so a plugged-in car could sit idle for several minutes or longer even though the price was below your opportunity price. Price Level, Scheduled Charging and their stops now keep running during the optimiser's own battery charging.

A force charge or force discharge you start yourself still pauses automatic EV charging. Update through HACS and restart Home Assistant.
