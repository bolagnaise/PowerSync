# Tesla Electric Dynamic Plan (Australia)

PowerSync supports Tesla Electric's Dynamic Plan in Australia. You pay a fixed
rate for each time of day, and Tesla credits exports at 90% of AEMO's
five-minute price, with a minimum of 0c. No API key is needed: PowerSync reads
the market price straight from AEMO.

## Before you allow battery control

Tesla's plan terms say you will not take part in other optimisation programs
for your Powerwall, and that manually overriding Tesla's control may affect
your warranty. PowerSync controlling the battery may breach those terms.
PowerSync therefore starts in Monitoring Mode on this plan: prices, costs and
the plan preview work, and no command is sent to the battery. Turn on **Let
PowerSync control my battery** only if you have read your agreement and accept
that.

## Setup

1. Choose **Tesla Electric — Dynamic Plan** as the electricity provider.
2. Choose your **Electricity network**. It is on your electricity bill.
3. Check the rates against your plan in the Tesla app, then save.

| Setting | Meaning |
| --- | --- |
| Peak rate | Cents per kWh including GST during the peak times. |
| Peak times | 24-hour local times on the hour or half hour, such as `15:00-21:00`. Separate two windows with a comma. |
| Midday (solar sponge) rate | The lower daytime rate. Leave this and its times blank if your plan has none. |
| Midday times | Same format as the peak times. |
| Off-peak rate | Applies at every other time. |
| Export credit (% of market price) | 90 on the published plan. |
| Daily supply charge ($) | Dollars per day. |
| Let PowerSync control my battery | Off by default. See the warning above. |

The prefilled rates come from Tesla's plan sheets of October 2026 (September
2026 for SA Power Networks). Energex had no published sheet, so its rates start
blank. Tesla can change rates at short notice; edit them through **Configure**
when it does.

## How prices are used

- Import prices are known for the whole plan. Export prices beyond the current
  five minutes are 90% of AEMO's forecast.
- Tesla keeps this plan's rates on the Powerwall itself, so automatic tariff
  sync starts off. PowerSync still refreshes its own price schedule.
- Tesla's sheets do not say how GST or network losses apply to exports, so the
  export price shown may differ slightly from your bill.
