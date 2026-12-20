<!-- release: v2.12.2163 -->

## Tesla Fleet charging hold now clears when a parked car wakes briefly

If a Tesla Fleet command was left unconfirmed, the automatic recovery checks the car itself, but it spaces out those checks so it doesn't keep a sleeping car awake. A check made while the car slept used up that slot. When the car later woke, for example because you opened the Tesla app, PowerSync could only wait for Home Assistant's ordinary Fleet updates. Those come too rarely to confirm the car had stopped, so a parked, idle car could stay blocked from new charging.

Now a fresh Fleet report counts as proof the car is awake, and PowerSync reads the car straight away, at most once every five minutes. It still never wakes the car or uses a paid refresh. Update through HACS and restart Home Assistant. The hold clears the next time the car is awake and not charging.
