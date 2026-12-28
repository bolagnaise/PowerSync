<!-- release: v2.12.2238 -->

## Plans now allow for overnight battery loss

A battery uses some energy to run itself. When it supplies a small load all night, that loss adds up, and the battery could run out before sunrise even though the plan said it would last.

- PowerSync now measures this loss on your own battery and keeps enough extra charge for it before selling.
- It needs five nights of steady, low-power battery use within 30 days before it changes your plan, and seven for the full effect. Until then your plan stays the same.
- If your battery has a noticeable loss, expect to sell a little less in the evening and buy less overnight.

This is part of **Learn battery efficiency** in the Smart Optimization settings, which is on by default. Turn that off to stop using it. An unexpected overnight load, such as hot water, can still empty the battery early. Update through HACS and restart Home Assistant.
