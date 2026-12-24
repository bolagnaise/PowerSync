<!-- release: v2.12.2201 -->

## A charging car no longer holds back the home battery's planned charge

When Smart Schedule charged a car while the plan was also charging the home battery from the grid, the battery could be left on a low charge rate for the rest of a cheap or free window while the car took the remaining import. PowerSync had lowered the battery's rate to make room beside the car, then read that lower rate as all the battery could take.

- The home battery's planned charge now comes first. The car slows down or pauses, and the battery returns to its planned rate at its next charge command, normally within five minutes.
- The car still uses import the battery's plan leaves spare.

This applies to batteries that PowerSync charges at a set rate, such as Sigenergy, when the site has an import limit. Charging that must finish by a departure time keeps its priority. No settings need changing.

Update through HACS and restart Home Assistant.
