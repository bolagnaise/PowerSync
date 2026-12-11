<!-- release: v2.12.2077 -->

## Amber entities are removed after switching to another provider

After changing the electricity provider from Amber to another retailer such as AGL, Amber-only entities stayed behind as Unavailable. These were the Amber metered cost and savings sensors, Amber Forecast Accuracy, and the Amber Forecast Confidence switch. They also still appeared on the PowerSync dashboard, in the Today so far and Optimiser settings cards. PowerSync now removes them when the integration loads without Amber pricing, as it already does for Flow Power. Amber setups, including Flow Power with Amber prices, keep them. Update through HACS and restart Home Assistant.
