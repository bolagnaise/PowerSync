<!-- release: v2.12.2225 -->

## Average cost per kWh survives short gaps in home usage data

If Home Load went missing for even one reading, "Average net energy cost" went blank until midnight, and the month-to-date average went blank until the next month.

PowerSync now measures how much is missing. It keeps showing the average while the gap is no more than about 2% of the day or month so far. After a larger gap, the average comes back once enough usage has been recorded.

- When an average is blank for this reason, the dashboard now says the home usage data is incomplete.
- An average that is already blank from an earlier version stays blank until midnight, or until the 1st for the month. PowerSync has no record of how large that older gap was.

Install the update, restart Home Assistant and refresh the dashboard. There is nothing to turn on.
