<!-- release: v2.12.1989 -->

## Free power windows keep charging the Powerwall while your cars charge

During a free power window (for example GloBird's 11am–2pm ZEROCHARGE), PowerSync could briefly stop the Powerwall's grid charge while a car was charging. For a minute or more the cars drew from the Powerwall instead of the free grid, until the next optimiser cycle restarted the charge.

This happened when a reading from the Powerwall gateway was slow. PowerSync could not confirm that the battery and the cars were allowed to charge together, so it stopped the battery charge. PowerSync now takes one fresh gateway reading before stopping. If the site's limits still allow both, the battery keeps charging from the grid. Sites with real import limits are still protected. Update through HACS and restart Home Assistant.
