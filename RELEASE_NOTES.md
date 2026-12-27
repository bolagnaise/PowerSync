<!-- release: v2.12.2229 -->

## Away Mode no longer underestimates overnight use

With **Away Mode** on, Smart Optimization could expect far less overnight use than an empty house really has. It then sold too much battery energy in the evening, and the battery ran out partway through the night.

PowerSync now looks at what the house uses at each time of day while you are away. Always-on appliances keep their full overnight share, and only the hours that really dropped are forecast lower. Longer trips are also no longer reduced twice.

This applies to every battery brand when Smart Optimization and Away Mode are both on. For the first day of a trip, hours not yet measured use your normal forecast. Update through HACS and restart Home Assistant. There is nothing to change in settings.
