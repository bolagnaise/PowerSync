<!-- release: v2.12.1888 -->

## EV charges from spare solar outside Smart Schedule windows

A plugged-in car with Smart Schedule or Solar Surplus on could sit at 0 A while solar was being exported, just because its next planned charging window was later in the day. PowerSync read the optimizer's "no plan here" as an instruction to pause.

The car now charges from live surplus solar outside its planned windows. Inside a planned window, or when the optimizer reports the car as unavailable, PowerSync still follows the plan as before. Update through HACS and restart Home Assistant.

## Home Load no longer jumps when a Tesla Wall Connector charge starts

For about a minute after a Wall Connector charge started, Home Load could jump up by the car's draw because a delayed, pre-start Wall Connector reading was treated as newer than the car's own charging power. An idle Wall Connector's few-watt standby reading could also show as about 2 kW of EV charging.

Wall Connector readings are now dated by when Tesla measured them and read as watts, so Home Load stays steady at charge start and an idle Wall Connector shows no charging. Applies to Tesla Wall Connector setups. Update through HACS and restart Home Assistant.

## Cost Neutral keeps EV plans the home battery can serve

With Cost Neutral on, a plan that charged the car from the home battery could be discarded in favour of native self-consumption, so the whole optimizer plan fell back every cycle.

PowerSync now keeps these plans when the car is allowed to use the home battery and the battery stays above the car's battery floor. Update through HACS and restart Home Assistant.

## Battery-only Smart Schedule charging respects the battery floor

A Smart Schedule car with Limit grid import and Stop at battery floor could get a plan that grid-charged the home battery to feed the car, and the plan could show the home battery drained well below the floor.

Such a car is now planned to charge only from home-battery energy above its floor and from solar, with no grid charging of the home battery on its behalf. Update through HACS and restart Home Assistant.
