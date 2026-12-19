<!-- release: v2.12.2145 -->

## Optimiser plan now shows solar charging in the measured history

On the PowerSync dashboard, the battery bar in the Optimiser plan showed every past charge as green Charge, even when the battery was charging from solar with nothing coming from the grid. The plan card never received your solar reading, so it couldn't tell solar charging from grid charging.

The measured part of the bar now shows yellow Solar charge when solar covered the charging and the grid wasn't importing. Charging that may have used grid power still shows as Charge.

Update through HACS and restart Home Assistant.
